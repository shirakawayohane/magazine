#!/usr/bin/env python3
"""
claude-magazine — 複数の Claude Max アカウントを「弾倉」のように自動装填する。

- 認証情報は macOS Keychain に置いたまま扱う（平文ファイルには書かない）
- 現用スロット : service="Claude Code-credentials" / account=$USER の JSON 内 claudeAiOauth
- 弾倉スロット : service="claude-magazine"        / account=<slug>
  ※ 現用スロットには MCP の OAuth (mcpOAuth) が同居しているので claudeAiOauth だけを差し替える

現用スロットの扱いには 2 つの約束がある（守らないと走っているセッションが落ちる）:
  1. トークンの更新（refresh）は Claude Code 本体だけの仕事。refresh token は
     使い捨てなので、弾倉が横から更新すると本体が握っている分が失効する。
     弾倉は読むだけで、書くのは弾を入れ替えるときだけ。
  2. 書くときは本体と同じ書き込みロック
     （<設定ディレクトリ>/.storage-write.lock）を取る。取らずに書くと、
     本体が更新した直後の内容を古い弾で踏み潰す。

残量の見方は 2 系統:
  1. statusLine 経由 … Claude Code が statusLine に渡す rate_limits（追加コストなし）
  2. usage API      … https://api.anthropic.com/api/oauth/usage

端末を横取りしたり、走っているプロセスを止めたりはしない。
Codex の共有サーバーには、常駐処理から認証情報の反映と更新を行う。
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import functools
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import select
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

VERSION = "0.1.5"

HOME = os.path.expanduser("~")


def _data_root() -> str:
    """設定と状態の置き場。

    既に ~/.claude-magazine があるならそれを使い続ける（作り直させない）。
    新規は ~/.config/magazine。MAGAZINE_HOME で明示指定もできる。
    """
    env = os.environ.get("MAGAZINE_HOME")
    if env:
        return os.path.expanduser(env)
    legacy = os.path.join(HOME, ".claude-magazine")
    if os.path.isdir(legacy):
        return legacy
    return os.path.join(HOME, ".config", "magazine")


def _detect_lang() -> str:
    """MAGAZINE_LANG > LC_ALL/LC_MESSAGES/LANG の順に見る。既定は英語。"""
    explicit = os.environ.get("MAGAZINE_LANG")
    if explicit:
        return "ja" if explicit.lower().startswith("ja") else "en"
    for k in ("LC_ALL", "LC_MESSAGES", "LANG"):
        v = os.environ.get(k)
        if v and v.lower().startswith("ja"):
            return "ja"
    return "en"


LANG = _detect_lang()


def _make_output_safe() -> None:
    """出力先が扱えない文字で落ちないようにする。

    Windows の既定コンソールは cp932 などになることがあり、✓ や █ を
    そのまま書くと UnicodeEncodeError で異常終了する。表示が崩れるのは
    許容できても、表示のせいでコマンドが失敗するのは許容できない。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream and hasattr(stream, "reconfigure"):
                enc = (getattr(stream, "encoding", "") or "").lower()
                if enc in ("utf-8", "utf8"):
                    continue
                stream.reconfigure(errors="replace")
        except (OSError, ValueError):
            pass


_make_output_safe()


def T(en: str, ja: str) -> str:
    """表示文字列。CLI では銃の比喩を使わず、素直な語で書く。"""
    return ja if LANG == "ja" else en
ROOT = _data_root()
ACCOUNTS_PATH = os.path.join(ROOT, "accounts.json")
STATE_PATH = os.path.join(ROOT, "state.json")
CONFIG_PATH = os.path.join(ROOT, "config.json")
LIVE_DIR = os.path.join(ROOT, "live")
LOG_PATH = os.path.join(ROOT, "logs", "mag.log")

LIVE_SERVICE = "Claude Code-credentials"


def _os_username() -> str:
    """Node の os.userInfo().username 相当（本体はこれを使う）。"""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:
        return os.environ.get("USERNAME") or os.path.basename(HOME)


def _live_account() -> str:
    """現用スロットの account 名。本体（2.1.260 で確認）と同じ決め方にする。

    ここがずれると別のエントリを読み書きしてしまい、本体からは「ログアウト
    した」ように見える。本体は $USER → os.userInfo().username の順に見て、
    英数と ._- 以外が混じっていたら claude-code-user に落とす。
    """
    try:
        name = os.environ.get("USER") or _os_username()
    except Exception:
        name = "claude-code-user"
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name or ""):
        return "claude-code-user"
    return name


LIVE_ACCOUNT = _live_account()
MAG_SERVICE = "claude-magazine"

CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
UA = "claude-cli/2.1.220 (external, cli)"

# ── Codex (ChatGPT) ─────────────────────────────────────────────────────
# Claude と違い認証は Keychain ではなく ~/.codex/auth.json（平文）に入る。
# 弾倉側の保管は Keychain（service=claude-magazine-codex）にして平文コピーを増やさない。
CODEX_AUTH_PATH = os.path.join(os.path.abspath(os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))), "auth.json")
CODEX_MAG_SERVICE = "claude-magazine-codex"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_UA = "codex-cli/0.145.0"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
TOKEN_URLS = [
    "https://console.anthropic.com/v1/oauth/token",
    "https://api.anthropic.com/v1/oauth/token",
]

DEFAULT_CONFIG = {
    # statusLine / usage API の使用率がこの値以上なら次弾へ（順送り＝使い切り運用なので高め。
    # 主軸はあくまで実ヒット検知で、これは「取りこぼしの保険」）
    "five_hour_threshold": 99.5,
    "seven_day_threshold": 99.5,
    # 実ヒット検知時、resets_at が取れなかった場合のクールダウン既定値（秒）
    "fallback_cooldown_five_hour": 5 * 3600,
    "fallback_cooldown_seven_day": 7 * 24 * 3600,
    # 装填直後に再ヒットした場合の連続切替の最短間隔（秒）— 暴走防止
    "min_switch_interval": 20,
    # mag run が live ファイルを見に行く間隔（秒）
    "live_poll_interval": 2.0,
    # mag watch が次のアカウントに移る使用率。
    # 枠を1%でも超えると、方針によっては従量課金へ流れて課金が発生する。
    # 超えてから気付いても遅いので、必ず手前で移る。
    "hotswap_threshold": 97.0,
    # 上限が近いほど短い間隔で見る。並列に走る workflow は数十秒で数%を消すので、
    # 一定間隔だと 97%→100% を丸ごと飛び越して課金域に入る。
    "poll_schedule": [[90.0, 3.0], [80.0, 8.0], [0.0, 20.0]],   # [使用率, 間隔秒]
    # 現用の5h使用率がここに達したら、次弾に軽いクエリを1発投げて事前検証する
    # （認証切れ・凍結などを事前に検出する。CLAUDE_CODE_OAUTH_TOKEN 経由で現用 Keychain には触れない）
    "warm_threshold": 50.0,
    "warm_model": "claude-haiku-4-5-20251001",
    # 上限で落ちた後の再開時、自動で送信するプロンプト（空なら送らない）
    "auto_continue_prompt": "",
    # 1 日 1 回、新しいリリースが出ていないか確認する（GitHub に問い合わせるだけ）
    "update_check": True,
    # 中継（mag relay）の待ち受けポート（127.0.0.1 のみ）
    "relay_port": 47821,
    # Codex の中継（openai_base_url の向け先）の待ち受けポート（127.0.0.1 のみ）
    "codex_relay_port": 47822,
    # magazine server が全アカウントの残量を取り直す間隔（秒）。使用中で上限が近いものは別に短い間隔で見る
    "server_usage_interval": 300,
}

# ── 小物 ────────────────────────────────────────────────────────────────
def now() -> float:
    return time.time()


def log(msg: str) -> None:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{stamp}] {msg}\n")


def read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp",
                               dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError as e:
                # A concurrent open or rename can temporarily deny replacement on Windows.
                if not IS_WINDOWS or getattr(e, "winerror", None) not in (5, 32) or attempt == 5:
                    raise
                time.sleep(0.01 * (2 ** attempt))
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(read_json(CONFIG_PATH, {}))
    return cfg


def accounts() -> list:
    return read_json(ACCOUNTS_PATH, [])


def save_accounts(a: list) -> None:
    write_json(ACCOUNTS_PATH, a)


def state() -> dict:
    return read_json(STATE_PATH, {"current": None, "cooldowns": {}, "last_switch": 0})


def save_state(s: dict) -> None:
    write_json(STATE_PATH, s)


@contextlib.contextmanager
def edit_state():
    """Keep read/modify/write together so other commands cannot erase updates."""
    with file_lock(STATE_PATH + ".lock"):
        s = state()
        before = json.dumps(s, sort_keys=True)
        yield s
        if json.dumps(s, sort_keys=True) != before:
            save_state(s)


_RELAY_CHANGE = threading.local()


def serialized_relay_change(fn):
    """Order relay setup before credential locks, including nested switch calls."""
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        if getattr(_RELAY_CHANGE, "held", False):
            return fn(*args, **kwargs)
        with file_lock(os.path.join(ROOT, "locks", "relay-setup.lock")):
            _RELAY_CHANGE.held = True
            try:
                return fn(*args, **kwargs)
            finally:
                _RELAY_CHANGE.held = False
    return wrapped


_CLAUDE_SWITCH = threading.local()


@contextlib.contextmanager
def claude_switch_lock():
    """Claude の現用スロットと state の現在弾を、ひとまとまりで読み書きする区間。

    `mag use` は「現用スロットを差し替える → 現在弾を手動選択として記録する」の
    2 段で進む。その間に常駐監視の reconcile が割り込むと、差し替え前の
    スロット（前の弾）と記録済みの新しい現在弾を見比べて「ずれている」と判断し、
    前の弾へ書き戻す。書き戻しは自動扱いなので手動選択の印が消え、
    数分後に「予備で動いている」とみなされてメインへ戻されてしまう。
    同じスレッドの入れ子は素通しにする（flock は同じプロセスでも二重取得で止まる）。
    """
    if getattr(_CLAUDE_SWITCH, "held", False):
        yield
        return
    with file_lock(os.path.join(ROOT, "locks", "claude-switch.lock")):
        _CLAUDE_SWITCH.held = True
        try:
            yield
        finally:
            _CLAUDE_SWITCH.held = False


def parse_iso(ts) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fmt_when(epoch: float | None) -> str:
    if not epoch:
        return "?"
    dt = datetime.fromtimestamp(epoch)
    delta = epoch - now()
    if delta <= 0:
        return "now"
    h, m = int(delta // 3600), int((delta % 3600) // 60)
    rel = f"{h}h{m:02d}m" if h else f"{m}m"
    return (f"{dt.strftime('%m/%d %H:%M')} (in {rel})" if LANG == "en"
            else f"{dt.strftime('%m/%d %H:%M')} (残り{rel})")


# ── 認証情報の保管 ──────────────────────────────────────────────────────
# macOS はログインキーチェーンを使う。Linux / Windows にはそれに当たる共通の
# 置き場が無いので、権限を絞ったファイルに置く。Claude Code 自身も macOS 以外では
# ~/.claude/.credentials.json に平文で置いているので、保護の強さはそれと同じ。
IS_MAC = sys.platform == "darwin"
IS_WINDOWS = os.name == "nt"
SECRETS_DIR = os.path.join(ROOT, "secrets")


def use_keychain() -> bool:
    # MAGAZINE_KEYCHAIN=0: ファイルに保存する（キーチェーンを開けない常駐サーバーや検証用）
    if os.environ.get("MAGAZINE_KEYCHAIN") == "0":
        return False
    return IS_MAC and shutil.which("security") is not None


def _secret_path(service: str, account: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", f"{service}__{account}")
    return os.path.join(SECRETS_DIR, safe + ".json")


def kc_read(service: str, account: str) -> dict | None:
    if use_keychain():
        r = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            return None
        raw = r.stdout.strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None
    return read_json(_secret_path(service, account), None)


def kc_write(service: str, account: str, data: dict) -> None:
    if use_keychain():
        payload = json.dumps(data, separators=(",", ":"))
        r = subprocess.run(
            ["security", "add-generic-password", "-U", "-s", service, "-a", account,
             "-D", "application password", "-w", payload],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            raise RuntimeError(f"Keychain 書き込み失敗 ({service}/{account}): {r.stderr.strip()}")
        return
    path = _secret_path(service, account)
    try:
        os.makedirs(SECRETS_DIR, exist_ok=True)
        harden_path(SECRETS_DIR, 0o700)
        write_json(path, data)
        harden_path(path, 0o600)
    except OSError as e:
        raise RuntimeError(f"認証情報の書き込みに失敗 ({service}/{account}): {e}")


def kc_delete(service: str, account: str) -> None:
    if use_keychain():
        subprocess.run(["security", "delete-generic-password", "-s", service, "-a", account],
                       capture_output=True, text=True)
        return
    try:
        os.remove(_secret_path(service, account))
    except OSError:
        pass


def harden_path(path: str, mode: int) -> None:
    """本人だけが読めるようにする。Windows は POSIX 権限が効かないので ACL で絞る。"""
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    if not IS_WINDOWS:
        return
    try:
        user = os.environ.get("USERNAME") or ""
        if not user:
            return
        subprocess.run(["icacls", path, "/inheritance:r", "/grant:r", f"{user}:(F)"],
                       capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass


# ── 現用スロット ────────────────────────────────────────────────────────
# macOS は Keychain。それ以外では Claude Code 自身が使う
# <CLAUDE_CONFIG_DIR or ~/.claude>/.credentials.json を読み書きする。
def claude_config_dir() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")


def claude_creds_file() -> str:
    return os.path.join(claude_config_dir(), ".credentials.json")


def isolated_claude_service(config_dir: str) -> str:
    """CLAUDE_CONFIG_DIR を変えたときに Claude Code が使う Keychain のサービス名。

    本体は `Claude Code-credentials-<sha256(設定ディレクトリ)の先頭8桁>` にする
    （2.1.260 で確認）。この規則が変わると回収に失敗して明示的にエラーになる。
    """
    d = unicodedata.normalize("NFC", config_dir)
    return f"{LIVE_SERVICE}-{hashlib.sha256(d.encode('utf-8')).hexdigest()[:8]}"


def live_service() -> str:
    """いま本体が使っている現用スロットのサービス名。

    設定ディレクトリを環境変数でずらしていると本体は別のエントリを使う。
    固定名を読み書きすると、本体から見て「ログアウトした」状態になる。
    """
    d = os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR")
    if d is None:
        d = os.environ.get("CLAUDE_CONFIG_DIR")
    return isolated_claude_service(d) if d else LIVE_SERVICE


def live_creds() -> dict:
    if use_keychain():
        return kc_read(live_service(), LIVE_ACCOUNT) or {}
    return read_json(claude_creds_file(), None) or {}


def write_live_creds(creds: dict) -> None:
    if use_keychain():
        kc_write(live_service(), LIVE_ACCOUNT, creds)
        return
    path = claude_creds_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_json(path, creds)
    harden_path(path, 0o600)


# 本体（2.1.259 以降）は現用スロットを書き換える前にこのロックを取る。
# proper-lockfile 互換で、印は <設定ディレクトリ>/.storage-write.lock というディレクトリ。
# 同じロックを取らずに書くと、本体がトークンを更新した直後に古い内容で上書きしてしまい、
# 走っているセッションが "Not logged in · Please run /login" を掴む。
STORAGE_LOCK_NAME = ".storage-write.lock"
STORAGE_LOCK_STALE = 15.0     # 本体が「放置された鍵」と見なす秒数


def storage_lock_path() -> str:
    return os.path.join(claude_config_dir(), STORAGE_LOCK_NAME)


@contextlib.contextmanager
def live_write_lock():
    """本体と同じ書き込みロックを握る。取れなかった場合も止めずに続ける
    （切り替えが永久に止まる方が困る）。握れたかどうかを yield する。"""
    path = storage_lock_path()
    held = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError as e:
        log(f"live_write_lock: 置き場を作れません ({e}) — ロック無しで続行")
        yield False
        return

    deadline = now() + STORAGE_LOCK_STALE + 5.0
    wait = 0.05
    while now() < deadline:
        try:
            os.mkdir(path)
            held = os.stat(path).st_mtime_ns
            break
        except FileExistsError:
            pass
        except OSError as e:
            log(f"live_write_lock: 使えません ({e}) — ロック無しで続行")
            break
        try:
            age = now() - os.stat(path).st_mtime
        except OSError:
            age = 0.0
        if age > STORAGE_LOCK_STALE:
            try:
                os.rmdir(path)      # 本体と同じ基準で放置された鍵を外す
            except OSError:
                pass
            continue
        time.sleep(wait)
        wait = min(wait * 2, 0.5)
    if held is None:
        log("live_write_lock: 取得できないまま続行します（本体と競合の可能性）")

    try:
        yield held is not None
    finally:
        if held is not None:
            try:
                if os.stat(path).st_mtime_ns == held:
                    os.rmdir(path)
            except OSError:
                pass


def current_oauth() -> dict | None:
    return live_creds().get("claudeAiOauth")


def install_oauth(oauth: dict) -> None:
    """現用スロットの claudeAiOauth だけを差し替える（mcpOAuth は温存）。

    稼働中のセッションは Keychain を都度読み直すため、書き換えが中途半端だと
    走っているセッションが "Not logged in · Please run /login" を掴んでしまう。
    そのため (1) 事前に中身を検証し (2) 本体と同じ書き込みロックを取り
    (3) 書き戻して読み直しで確認し (4) 壊れていたら即座に元へ戻す。
    """
    token = (oauth or {}).get("accessToken")
    if not token or not str(token).startswith("sk-ant-"):
        raise RuntimeError(T("The credential to activate is malformed (bad accessToken)", "有効化しようとした認証情報が壊れています（accessToken が不正）"))
    exp = oauth.get("expiresAt")
    if exp and (exp / 1000.0) <= now():
        raise RuntimeError(T("The credential to activate has an expired accessToken", "有効化しようとした認証情報の accessToken が期限切れです"))

    # 読み → 差し替え → 書き の一連を丸ごとロックの中でやる。
    # 途中で本体が更新すると、その新しい弾を古い内容で踏み潰してしまう。
    with live_write_lock() as locked:
        before = live_creds()
        creds = dict(before)
        creds["claudeAiOauth"] = oauth

        last_err = None
        for attempt in range(3):
            try:
                write_live_creds(creds)
            except RuntimeError as e:
                last_err = e
                time.sleep(0.2)
                continue
            back = live_creds().get("claudeAiOauth") or {}
            if back.get("accessToken") == token:
                log(f"install: 現用スロットを差し替えました "
                    f"(expires={fmt_when(exp / 1000.0 if exp else None)}, lock={'取得' if locked else '無し'})")
                return
            last_err = RuntimeError("書き戻しの確認に失敗しました")
            time.sleep(0.2)

        # ここまで来たら壊れている可能性がある。元の弾に戻す。
        if before.get("claudeAiOauth"):
            try:
                write_live_creds(before)
                log("install_oauth: 失敗したため元の弾へロールバックしました")
            except RuntimeError:
                log("install_oauth: ロールバックにも失敗（要 `claude auth login`）")
    raise last_err or RuntimeError(T("Failed to write the credential", "認証情報の書き込みに失敗しました"))


def stored_oauth(slug: str) -> dict | None:
    d = kc_read(MAG_SERVICE, slug)
    if not d:
        return None
    return d.get("claudeAiOauth", d)


def store_oauth(slug: str, oauth: dict) -> None:
    kc_write(MAG_SERVICE, slug, {"claudeAiOauth": oauth})


# ── OAuth / usage API ───────────────────────────────────────────────────
class Limited(Exception):
    """API が 429 を返した = そのアカウントは上限に当たっている。"""

    def __init__(self, kind: str | None, resets_at: float | None):
        self.kind = kind
        self.resets_at = resets_at


def http_json(url: str, token: str = None, body: dict = None, timeout: int = 15):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["anthropic-beta"] = "oauth-2025-04-20"
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            reset = e.headers.get("anthropic-ratelimit-unified-reset")
            status = (e.headers.get("anthropic-ratelimit-unified-status") or "").lower()
            kind = "seven_day" if "week" in status or "seven" in status else "five_hour"
            ra = None
            if reset:
                try:
                    ra = float(reset)
                except ValueError:
                    ra = parse_iso(reset)
            raise Limited(kind, ra)
        raise


def refresh_oauth(oauth: dict) -> dict | None:
    """refreshToken で accessToken を更新した新しい oauth を返す（失敗時 None）。"""
    rt = oauth.get("refreshToken")
    if not rt:
        return None
    body = {"grant_type": "refresh_token", "refresh_token": rt, "client_id": CLIENT_ID}
    for url in TOKEN_URLS:
        try:
            d = http_json(url, body=body)
        except Limited:
            raise
        except Exception:
            continue
        if not d or "access_token" not in d:
            continue
        new = dict(oauth)
        new["accessToken"] = d["access_token"]
        if d.get("refresh_token"):
            new["refreshToken"] = d["refresh_token"]
        if d.get("expires_in"):
            new["expiresAt"] = int((now() + float(d["expires_in"])) * 1000)
        return new
    return None


def is_live_oauth(oauth: dict) -> bool:
    """この認証情報が、いま現用スロットに入っているものか。"""
    rt = (oauth or {}).get("refreshToken")
    return bool(rt) and (current_oauth() or {}).get("refreshToken") == rt


@contextlib.contextmanager
def file_lock(path: str):
    """プロセス間・スレッド間の排他（ファイルごとに別の fd を開くので両方に効く）。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+") as f:
        if os.name == "nt":
            import msvcrt
            # 中身は書かない: 他のスレッドが鍵をかけた範囲へ書くと PermissionError になる。
            # Windows はファイル末尾より先のバイトにも鍵をかけられる。
            f.seek(0)
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)


def ensure_fresh(slug: str | None, oauth: dict) -> dict:
    """期限切れ間近なら refresh し、保管庫にも書き戻す。

    ただし現用スロットに入っている弾には絶対に触らない。Anthropic の
    refresh token は使い捨て（使うと次のものに切り替わる）なので、本体と
    弾倉の両方が更新しにいくと、負けた方が握っているトークンが失効する。
    本体が負けると、走っているセッションが
    "Not logged in · Please run /login" で止まる。
    現用の更新は本体だけの仕事にして、弾倉は sync_live_credentials で追従する。
    """
    exp = oauth.get("expiresAt")
    if exp and (exp / 1000.0) - now() > 120:
        return oauth
    if is_live_oauth(oauth):
        return oauth
    if not slug:
        return refresh_oauth(oauth) or oauth
    # refresh token は使い捨て。中継・常駐監視・手で打った mag が同時に更新すると、
    # 負けた側のトークンが失効する。プロセスをまたいで 1 人ずつにし、
    # 鍵を取れたら保管庫を読み直す（先に誰かが更新していればそれを使う）。
    with file_lock(os.path.join(ROOT, "locks", f"refresh-{slug}.lock")):
        latest = stored_oauth(slug) or oauth
        exp = latest.get("expiresAt")
        if exp and (exp / 1000.0) - now() > 120:
            return latest
        new = refresh_oauth(latest)
        if not new:
            return latest
        store_oauth(slug, new)
        log(f"refresh: {slug} のトークンを更新しました（現用ではない弾）")
        return new


def fetch_usage(oauth: dict) -> dict:
    return http_json(USAGE_URL, token=oauth["accessToken"])


def usage_summary(u: dict) -> dict:
    """アカウント全体の逼迫度を返す。

    weekly_scoped（Fable/Opus など特定モデルだけの週次枠）は、その枠が 100% でも
    他モデルは動く。アカウント全体の可否に混ぜると使える弾を誤って捨てるので、
    全体判定には unscoped の枠だけを使い、モデル別は参考情報として別に返す。
    """
    out = {}
    for k in ("five_hour", "seven_day"):
        blk = (u or {}).get(k) or {}
        out[k] = {
            "pct": blk.get("utilization"),
            "resets_at": parse_iso(blk.get("resets_at")),
        }
    scoped = []
    for lim in (u or {}).get("limits") or []:
        if not isinstance(lim.get("percent"), (int, float)):
            continue
        sc = lim.get("scope") or {}
        model = (sc.get("model") or {}).get("display_name")
        if lim.get("group") == "weekly" and model:
            scoped.append({"model": model, "pct": lim["percent"],
                           "resets_at": parse_iso(lim.get("resets_at"))})
        elif lim.get("group") == "weekly" and not model:
            # unscoped の週次はアカウント全体の枠。より厳しい方を採用する。
            if out["seven_day"]["pct"] is None or lim["percent"] > out["seven_day"]["pct"]:
                out["seven_day"] = {"pct": lim["percent"],
                                    "resets_at": parse_iso(lim.get("resets_at")) or out["seven_day"]["resets_at"]}
    out["scoped"] = scoped
    # 従量課金（プラン枠を超えた分の課金）の状態。枠を使い切ったあと、ここが
    # 有効だと黙って課金が始まる。無効なら単に止まる。どちらなのかは
    # 当たってからでは遅いので、残量と一緒に見えるようにしておく。
    eu = (u or {}).get("extra_usage") or {}
    out["metered"] = {
        "enabled": eu.get("is_enabled"),
        "limit_reached": eu.get("spend_limit_reached"),
        "reason": eu.get("disabled_reason"),
        "used": eu.get("used_credits"),
        "monthly_limit": eu.get("monthly_limit"),
    }
    return out


WINDOW_LABEL = {"five_hour": "5h", "seven_day": "7d"}


def peak_window(p: dict | None) -> tuple[str | None, float | None]:
    """probe 結果のうち、報告されている枠で最も逼迫したもの (kind, pct)。"""
    best = (None, None)
    for k in ("five_hour", "seven_day"):
        pct = ((p or {}).get(k) or {}).get("pct")
        if pct is not None and (best[1] is None or pct > best[1]):
            best = (k, pct)
    return best


# ── Codex: 認証スロットの読み書き ───────────────────────────────────────
def codex_live_auth() -> dict | None:
    return read_json(CODEX_AUTH_PATH, None)


def codex_install_auth(auth: dict) -> None:
    """~/.codex/auth.json を差し替える。書き込みは原子的に行い、壊れたら元へ戻す。"""
    tok = (auth or {}).get("tokens") or {}
    if not tok.get("access_token") or not tok.get("refresh_token"):
        raise RuntimeError(T("The Codex credential to activate is malformed", "有効化しようとした Codex の認証情報が壊れています"))
    before = codex_live_auth()
    tmp = CODEX_AUTH_PATH + ".mag.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(auth, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CODEX_AUTH_PATH)
    back = codex_live_auth() or {}
    if (back.get("tokens") or {}).get("access_token") != tok["access_token"]:
        if before:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(before, f, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, CODEX_AUTH_PATH)
        raise RuntimeError(T("Codex credential write-back check failed (rolled back)", "Codex 認証の書き戻し確認に失敗（元に戻しました）"))


def codex_stored_auth(slug: str) -> dict | None:
    return kc_read(CODEX_MAG_SERVICE, slug)


def codex_store_auth(slug: str, auth: dict) -> None:
    kc_write(CODEX_MAG_SERVICE, slug, auth)


def jwt_claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        import base64
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:
        return {}


def codex_identity(auth: dict) -> dict:
    """id_token からメールとプランを取り出す。"""
    c = jwt_claims(((auth or {}).get("tokens") or {}).get("id_token") or "")
    a = c.get("https://api.openai.com/auth") or {}
    return {
        "email": c.get("email") or "unknown",
        "plan": a.get("chatgpt_plan_type"),
        "account_id": a.get("chatgpt_account_id"),
        "exp": c.get("exp"),
    }


def codex_refresh(auth: dict, timeout: float = 20) -> tuple[dict | None, str | None]:
    """(更新後の auth, 失効理由) を返す。

    OpenAI の refresh token は 1 回使うたびに新しいものへ回り、古い方は
    その場で無効になる。なので 400/401 は「通信できなかった」ではなく
    「この認証情報はもう蘇らない（再ログインが要る）」を意味する。
    圏外などの一時的な失敗と混ぜないよう、理由を分けて返す。
    """
    tok = (auth or {}).get("tokens") or {}
    rt = tok.get("refresh_token")
    if not rt:
        return None, T("no refresh token is stored", "refresh token が保管されていません")
    body = {"client_id": CODEX_CLIENT_ID, "grant_type": "refresh_token",
            "refresh_token": rt, "scope": "openid profile email"}
    try:
        req = urllib.request.Request(
            CODEX_TOKEN_URL, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "User-Agent": CODEX_UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code not in (400, 401):
            return None, None
        try:
            msg = ((json.loads(e.read().decode()) or {}).get("error") or {}).get("message")
        except Exception:
            msg = None
        return None, msg or T("this sign-in has expired", "このログインは失効しています")
    except Exception:
        return None, None
    if not j.get("access_token"):
        return None, None
    new = json.loads(json.dumps(auth))
    new.setdefault("tokens", {})
    new["tokens"]["access_token"] = j["access_token"]
    for k in ("id_token", "refresh_token"):
        if j.get(k):
            new["tokens"][k] = j[k]
    new["last_refresh"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return new, None


def codex_ensure_fresh(slug: str | None, auth: dict, verify: bool = False) -> tuple[dict, str | None, bool]:
    """(使える auth, 失効理由, サーバーで確かめられたか)。更新できたら保管庫へ書き戻す。

    verify=True では期限に関わらず必ず 1 回更新する。現用スロットを踏み潰す前に
    「この弾はまだ生きているか」を確かめるため。refresh token はローテーションする
    ので、保管したスナップショットは本体が 1 度更新しただけで死ぬ。死んだ弾を
    装填すると codex 側が auth.json を消してしまい、生きていたログインまで失う。

    3 つ目は、この呼び出しでサーバーの返事を得られたか。圏外で確かめられなかった
    ときは False で、手元の auth をそのまま返す。生死の分からない弾を装填しては
    いけない（直前に失効と判定した弾を圏外の隙に装填してしまい、以後に始めた
    codex セッションが全部止まった）。装填するかどうかは呼び出し側が決める。
    """
    exp = jwt_claims(((auth or {}).get("tokens") or {}).get("access_token") or "").get("exp")
    if not verify and exp and exp - now() > 300:
        return auth, None, False
    new, dead = codex_refresh(auth)
    if dead:
        return auth, dead, True
    if not new:
        return auth, None, False     # 通信できないだけ。生死は分からない
    if slug:
        codex_store_auth(slug, new)
        codex_note_plan(slug, new)
    return new, None, True


def codex_note_plan(slug: str, auth: dict) -> None:
    """更新したログインのプランを登録に写す。

    プランは登録したときの id_token から取っていたので、後でプランを変えても
    `mag status` に古いプランが出続けた（2026-12-17 に promax へ変えたあとも pro と出ていた）。
    """
    plan = codex_identity(auth).get("plan")
    if not plan:
        return
    accs = accounts()
    a = next((x for x in accs if x.get("slug") == slug), None)
    if a is None or a.get("plan") == plan:
        return
    a["plan"] = plan
    save_accounts(accs)


def codex_sync_live() -> str | None:
    with codex_auth_lock():
        return _codex_sync_live()


def _codex_sync_live() -> str | None:
    """現用の auth.json を、持ち主の保管スロットへ書き戻す。

    codex 本体もトークンを更新するので、その瞬間に保管庫のスナップショットは
    失効する。現用を上書きする前にここを通しておかないと、切り替えて戻った
    ときに死んだ弾を掴む。戻り値は持ち主の slug。
    """
    live = codex_live_auth() or {}
    rt = (live.get("tokens") or {}).get("refresh_token")
    if not rt:
        return None
    accs = accounts_of("codex")
    for a in accs:
        if ((codex_stored_auth(a["slug"]) or {}).get("tokens") or {}).get("refresh_token") == rt:
            return a["slug"]          # 保管庫は既に最新
    email = (codex_identity(live).get("email") or "").lower()
    live_at = parse_iso(live.get("last_refresh")) or 0
    for a in accs:
        if email and (a.get("email") or "").lower() == email:
            stored = codex_stored_auth(a["slug"]) or {}
            if (parse_iso(stored.get("last_refresh")) or 0) > live_at:
                # 保管庫の方が新しい＝`mag login` で入れ直した直後。現用（古く、
                # たいてい失効済み）で上書きすると、入れ直したログインをその場で失い、
                # 何度ログインし直しても戻れなくなる（実際に起きた）。新しい方を残す。
                return a["slug"]
            codex_store_auth(a["slug"], live)
            log(f"sync: {a['slug']} の保管トークンを現用の最新版に更新（rotation 追従）")
            return a["slug"]
    return None


CODEX_SESSIONS_DIR = os.path.join(os.path.dirname(CODEX_AUTH_PATH), "sessions")


def codex_session_recently_active(within: float = 1800) -> bool:
    """直近 within 秒に書き込まれた codex セッションがあるか。

    走っているセッションがあるかの目安。セッションは 1 ターンごとに
    自分の JSONL へ追記するので、最終更新が新しければ誰かが使っている。
    """
    if not os.path.isdir(CODEX_SESSIONS_DIR):
        return False
    cutoff = now() - within
    for root, _dirs, names in os.walk(CODEX_SESSIONS_DIR):
        for n in names:
            if not n.endswith(".jsonl"):
                continue
            try:
                if os.path.getmtime(os.path.join(root, n)) >= cutoff:
                    return True
            except OSError:
                continue
    return False


def codex_switch_note(name: str) -> str | None:
    if codex_relay_enabled():
        return None              # 中継中は次の接続から切り替わる
    if os.path.lexists(codex_daemon_socket()) or not codex_session_recently_active():
        return None
    return T(f"  note: standalone Codex processes may still use the previous account instead of {name}. "
             "Only the default shared server supports switching without restarting.",
             f"  注: 独立して動く Codex は {name} に切り替わらない場合があります。"
             "再起動せず切り替えられるのは共有サーバーです。")


def codex_daemon_socket() -> str:
    return os.path.join(os.path.dirname(CODEX_AUTH_PATH),
                        "app-server-control", "app-server-control.sock")


class CodexLocalRPC:
    """Persistent local WebSocket; handles the auth host's refresh requests."""
    def __init__(self, on_request=None):
        self.on_request = on_request

    def __enter__(self):
        self.deadline = time.monotonic() + 8
        self.sock = socket.socket(socket.AF_UNIX)
        self.request_id = 0
        try:
            self.sock.settimeout(8)
            self.sock.connect(os.path.realpath(codex_daemon_socket()))
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall(("GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                               "Connection: Upgrade\r\nSec-WebSocket-Key: " + key +
                               "\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            header = b""
            while not header.endswith(b"\r\n\r\n"):
                if len(header) >= 8192:
                    raise ValueError("oversized handshake")
                header += self.read(1)
            lines = header.decode("ascii").split("\r\n")
            headers = {name.lower(): value.strip() for name, value in
                       (line.split(":", 1) for line in lines[1:] if ":" in line)}
            expected = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            if " 101 " not in lines[0] or headers.get("sec-websocket-accept") != expected:
                raise ValueError("invalid websocket handshake")
            self.rpc("initialize", {"clientInfo": {"name": "magazine", "version": VERSION},
                                    "capabilities": {"experimentalApi": True}})
            self.send({"method": "initialized", "params": {}})
            return self
        except Exception:
            self.sock.close()
            raise

    def __exit__(self, *args):
        self.sock.close()

    def read(self, n):
        data = b""
        while len(data) < n:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise OSError("server disconnected")
            data += chunk
        return data

    def frame(self, data, opcode=1):
        mask = os.urandom(4)
        n = len(data)
        if n > 65535:
            raise ValueError("oversized outgoing message")
        head = bytes([128 | opcode, 128 | n]) if n < 126 else bytes([128 | opcode, 254]) + struct.pack("!H", n)
        self.sock.settimeout(8)
        self.sock.sendall(head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def send(self, message):
        self.frame(json.dumps(message).encode())

    def receive(self):
        while True:
            head = self.read(2)
            n = head[1] & 127
            if n == 126:
                n = struct.unpack("!H", self.read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self.read(8))[0]
            if n > 4 * 1024 * 1024 or head[1] & 128 or head[0] & 112 or not head[0] & 128:
                raise ValueError("unsupported websocket frame")
            data = self.read(n)
            opcode = head[0] & 15
            if opcode == 9:
                if n > 125:
                    raise ValueError("invalid ping")
                self.frame(data, 10)
                continue
            if opcode == 10:
                continue
            if opcode != 1:
                raise ValueError("unexpected websocket frame")
            message = json.loads(data)
            if not isinstance(message, dict):
                raise ValueError("invalid message")
            return message

    def dispatch(self, message):
        if "method" not in message or "id" not in message:
            return
        try:
            if self.on_request is None:
                raise ValueError("unsupported server request")
            result = self.on_request(message["method"], message.get("params") or {})
            reply = {"id": message["id"], "result": result}
        except Exception:
            # Provider error text and request parameters may contain credentials.
            reply = {"id": message["id"], "error": {"code": -32603,
                     "message": "magazine could not renew authentication; check mag status"}}
        self.send(reply)

    def rpc(self, method, params):
        self.request_id += 1
        request_id = self.request_id
        self.deadline = time.monotonic() + 8
        self.send({"id": request_id, "method": method, "params": params})
        while True:
            message = self.receive()
            if "method" in message:
                self.dispatch(message)
            elif message.get("id") == request_id:
                if "error" in message or not isinstance(message.get("result"), dict):
                    raise ValueError("request failed")
                return message["result"]

    def poll(self, timeout=1):
        if select.select([self.sock], [], [], timeout)[0]:
            self.deadline = time.monotonic() + 8
            self.dispatch(self.receive())


def codex_sync_state_path() -> str:
    # Only coordination/health data. auth.json remains the credential source.
    return os.path.join(ROOT, "codex-auth-sync.json")


def codex_daemon_busy_count(client) -> int | None:
    """Only when a handover is needed: N thread reads + two lists, max 500 threads."""
    deadline = time.monotonic() + 8
    try:
        def loaded():
            ids, cursor = set(), None
            for _ in range(10):
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                result = client.rpc("thread/loaded/list", {"cursor": cursor, "limit": 100})
                data = result.get("data")
                if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
                    raise ValueError("invalid thread list")
                ids.update(data)
                if len(ids) > 500:
                    raise ValueError("too many threads")
                cursor = result.get("nextCursor")
                if cursor is None:
                    return ids
            raise ValueError("too many pages")
        ids = loaded()
        busy = 0
        for thread_id in ids:
            if time.monotonic() >= deadline:
                raise TimeoutError()
            result = client.rpc("thread/read", {"threadId": thread_id, "includeTurns": False})
            status = result["thread"]["status"]["type"]
            if status == "active":
                busy += 1
            elif status not in ("idle", "systemError"):
                raise ValueError("unknown thread status")
        return busy if ids == loaded() else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


_CODEX_HELD_LOCKS = threading.local()


@contextlib.contextmanager
def codex_auth_lock(suffix=".mag.lock", blocking=True):
    # Reentrant for refresh requests received while an auth RPC is in flight.
    path = CODEX_AUTH_PATH + suffix
    held = _CODEX_HELD_LOCKS.__dict__
    if path in held:
        yield held[path]
        return
    os.makedirs(os.path.dirname(CODEX_AUTH_PATH), exist_ok=True)
    with open(path, "a+") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(lock.fileno()).st_size == 0:
                    lock.write("0"); lock.flush()
                lock.seek(0)
                while True:
                    try:
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if not blocking:
                            raise BlockingIOError() from None
                        time.sleep(0.05)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
        else:
            held[path] = lock
            try:
                yield lock
            finally:
                del held[path]
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def codex_sync_report(status, request_id=None):
    with codex_auth_lock(".mag-state.lock"):
        current = read_json(codex_sync_state_path(), {})
        if request_id is not None and current.get("id") != request_id:
            return
        current.update(status=status, checked_at=now())
        write_json(codex_sync_state_path(), current)


def codex_apply_selection() -> bool:
    """Start one persistent auth host. Never restart Codex or stop conversations."""
    if not os.path.lexists(codex_daemon_socket()):
        print(T("  No shared Codex server found. New sessions will use the saved login; "
                "standalone processes need their own restart.",
                "  Codex 共有サーバーは見つかりません。新しいセッションは保存した認証を使います。"
                "独立して動くプロセスは再起動が必要です。"))
        return True
    try:
        # Retire requests left by the previous deferred-restart implementation.
        # A running legacy worker checks this queue before restarting anything.
        legacy = os.path.join(ROOT, "codex-restart.json")
        if os.path.exists(legacy):
            import fcntl
            with open(legacy + ".lock", "a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                old = read_json(legacy, {})
                if old.get("status") == "pending":
                    write_json(legacy, {**old, "status": "superseded"})
        with codex_auth_lock(".mag-state.lock"):
            write_json(codex_sync_state_path(), {"id": uuid.uuid4().hex, "status": "pending", "at": now()})
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "_codex-auth-worker"],
                             env={**os.environ, "MAGAZINE_HOME": ROOT,
                                  "CODEX_HOME": os.path.dirname(CODEX_AUTH_PATH)},
                             cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except (OSError, ImportError):
        with contextlib.suppress(OSError, ImportError):
            codex_sync_report("failed")
        print(T("  Login saved, but the authentication monitor could not start. Retry `mag use <alias>`.",
                "  認証は保存済みですが、認証の常駐監視を起動できません。`mag use <alias>` を再実行してください。"),
              file=sys.stderr)
        return False
    print(T("  Login saved. Once conversations finish, magazine will apply it without restarting Codex and keep its tokens fresh. "
            "Check `mag status` for confirmation.",
            "  認証を保存しました。会話の処理終了後、Codexを再起動せずに反映し、magazineが認証の更新を続けます。"
            "`mag status` で反映状況を確認できます。"))
    return True


class CodexAuthError(Exception):
    def __init__(self, status):
        self.status = status
        super().__init__(status)


def codex_auth_tokens(auth):
    tokens = (auth or {}).get("tokens") or {}
    identity = codex_identity(auth)
    account_id = tokens.get("account_id") or identity.get("account_id")
    if not tokens.get("access_token") or not tokens.get("refresh_token") or not account_id:
        raise CodexAuthError("reauthentication_required")
    if auth.get("OPENAI_API_KEY") or auth.get("auth_mode") not in (None, "chatgpt"):
        raise CodexAuthError("reauthentication_required")
    return {"accessToken": tokens["access_token"], "chatgptAccountId": account_id,
            "chatgptPlanType": identity.get("plan")}


class CodexAuthSync:
    def __init__(self):
        self.applied = None
        self.applied_auth = None
        self.request_id = None
        self.last_report = 0
        self.failed_tokens = None
        self.needs_refresh_for = None
        self.next_idle_check = 0

    def live(self, previous_account_id=None):
        """Caller holds the shared selection/refresh lock."""
        auth = codex_live_auth() or {}
        tokens = codex_auth_tokens(auth)
        signature = (tokens["accessToken"], (auth.get("tokens") or {}).get("refresh_token"))
        if self.failed_tokens == signature:
            raise CodexAuthError("reauthentication_required")
        expires = jwt_claims(tokens["accessToken"]).get("exp")
        unauthorized = (previous_account_id == tokens["chatgptAccountId"] and tokens == self.applied)
        if unauthorized or (isinstance(expires, (int, float)) and expires <= now() + 300):
            new, dead = codex_refresh(auth, timeout=6)
            if dead:
                self.failed_tokens = signature
                raise CodexAuthError("reauthentication_required")
            if not new:
                raise CodexAuthError("refresh_failed")
            # Save rotation before contacting the daemon; never resurrect an old token.
            try:
                codex_install_auth(new)
                codex_sync_live()
            except (OSError, RuntimeError):
                raise CodexAuthError("storage_failed") from None
            tokens = codex_auth_tokens(new)
        return tokens

    def refresh_request(self, method, params):
        if method != "account/chatgptAuthTokens/refresh":
            raise ValueError("unsupported server request")
        try:
            with codex_auth_lock():
                tokens = self.refresh_runtime(params.get("previousAccountId"))
                if self.applied and tokens["chatgptAccountId"] == self.applied["chatgptAccountId"]:
                    # Codex installs a successful refresh response itself. Do
                    # not run login/start again during the in-flight turn.
                    self.applied = tokens
                    live = codex_live_auth() or {}
                    if codex_auth_tokens(live)["chatgptAccountId"] == tokens["chatgptAccountId"]:
                        self.applied_auth = live
                self.needs_refresh_for = None
                return tokens
        except CodexAuthError as exc:
            self.needs_refresh_for = params.get("previousAccountId")
            codex_sync_report(exc.status)
            raise
        except OSError:
            self.needs_refresh_for = params.get("previousAccountId")
            codex_sync_report("storage_failed")
            raise

    def refresh_runtime(self, previous_account_id):
        current = codex_auth_tokens(codex_live_auth() or {})
        if previous_account_id == current["chatgptAccountId"]:
            return self.live(previous_account_id)
        # A switch can be pending while an older account's turn finishes.
        # Renew that turn's account without overwriting the selected file.
        if not self.applied or previous_account_id != self.applied["chatgptAccountId"]:
            raise CodexAuthError("reauthentication_required")
        auth = self.applied_auth
        owner = None
        for account in accounts_of("codex"):
            candidate = codex_stored_auth(account["slug"]) or {}
            candidate_id = (candidate.get("tokens") or {}).get("account_id") or codex_identity(candidate).get("account_id")
            if candidate_id == previous_account_id:
                owner = account["slug"]
                if (parse_iso(candidate.get("last_refresh")) or 0) > (parse_iso(auth.get("last_refresh")) or 0):
                    auth = candidate
                break
        tokens = codex_auth_tokens(auth)
        signature = (tokens["accessToken"], (auth.get("tokens") or {}).get("refresh_token"))
        if self.failed_tokens == signature:
            raise CodexAuthError("reauthentication_required")
        if tokens["accessToken"] == self.applied["accessToken"]:
            # Without a vault slot we cannot safely preserve this rotation
            # while another account occupies the selected credential file.
            if owner is None:
                raise CodexAuthError("reauthentication_required")
            new, dead = codex_refresh(auth, timeout=6)
            if dead:
                self.failed_tokens = signature
                raise CodexAuthError("reauthentication_required")
            if not new:
                raise CodexAuthError("refresh_failed")
            auth = new
            tokens = codex_auth_tokens(new)
        self.applied_auth = auth
        if owner is not None:
            try:
                codex_store_auth(owner, auth)
            except (OSError, RuntimeError):
                raise CodexAuthError("storage_failed") from None
        return tokens

    def tick(self, client):
        with codex_auth_lock():
            request = read_json(codex_sync_state_path(), {})
            if self.needs_refresh_for is not None:
                self.refresh_runtime(self.needs_refresh_for)
            self.needs_refresh_for = None
            tokens = self.live()
            if tokens != self.applied or self.request_id != request.get("id"):
                if now() < self.next_idle_check:
                    return
                busy = codex_daemon_busy_count(client)
                if busy != 0:
                    codex_sync_report("pending", request.get("id"))
                    self.next_idle_check = now() + 5
                    return
                self.next_idle_check = 0
                # The lock covers both selection and RPC, so an older snapshot
                # cannot be installed over a newly selected account.
                try:
                    codex_sync_live()
                except (OSError, RuntimeError):
                    raise CodexAuthError("storage_failed") from None
                result = client.rpc("account/login/start", {"type": "chatgptAuthTokens", **tokens})
                if result.get("type") != "chatgptAuthTokens":
                    raise ValueError("external authentication not confirmed")
                observed = client.rpc("getAuthStatus", {"includeToken": True, "refreshToken": False})
                if observed.get("authToken") != tokens["accessToken"]:
                    raise ValueError("authentication application unconfirmed")
                self.applied = tokens
                self.applied_auth = codex_live_auth()
                self.request_id = request.get("id")
                codex_sync_report("active", self.request_id)
                self.last_report = now()
            elif now() - self.last_report >= 10:
                codex_sync_report("active", self.request_id)
                self.last_report = now()


def cmd_codex_auth_worker(args) -> int:
    # One owner per auth file, including launch races and different terminals.
    with codex_auth_lock(".mag-worker.lock", blocking=False) as worker:
        if worker is None:
            return 0
        while True:
            try:
                sync = CodexAuthSync()
                with CodexLocalRPC(on_request=sync.refresh_request) as client:
                    retry_at = 0
                    while True:
                        if time.monotonic() >= retry_at:
                            try:
                                sync.tick(client)
                            except CodexAuthError as exc:
                                codex_sync_report(exc.status)
                                retry_at = time.monotonic() + 5
                        # Service server refresh requests even during retry backoff.
                        client.poll(1)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                # Keep the owner alive during daemon restarts / sleep / transport
                # failure. No credentials or upstream error messages are logged.
                codex_sync_report("reconnecting")
                time.sleep(5)


def print_codex_sync_status():
    request = read_json(codex_sync_state_path(), {})
    status = request.get("status")
    if not status:
        return
    if now() - request.get("checked_at", request.get("at", 0)) > 30:
        text = T("authentication monitor is not responding; retry mag use <alias>",
                 "認証の常駐監視が応答していません。mag use <alias> を再実行してください")
    else:
        texts = {
            "pending": T("authentication application pending; waiting for conversations to finish", "認証の反映待ち・会話の処理終了を待っています"),
            "active": T("login applied without restart; authentication monitor active", "再起動せず認証を反映済み・認証の常駐監視が稼働中"),
            "reconnecting": T("authentication monitor reconnecting; retry mag use <alias> if this persists", "認証の常駐監視が再接続中。続く場合はmag use <alias>を再実行してください"),
            "refresh_failed": T("token renewal failed; checking network and retrying", "認証の更新に失敗。接続を確認しながら再試行中"),
            "storage_failed": T("could not save renewed credentials; check the credential store, then retry mag use <alias>", "更新した認証を保存できません。認証の保管先を確認し、mag use <alias>を再実行してください"),
            "reauthentication_required": T("sign-in needs renewal; run mag login codex <alias>, then mag use <alias>", "再ログインが必要です。mag login codex <alias>の後、mag use <alias>を実行してください"),
            "failed": T("authentication monitor could not start; retry mag use <alias>", "認証の常駐監視を起動できません。mag use <alias>を再実行してください"),
        }
        text = texts.get(status, T("authentication application unconfirmed", "認証の反映を確認できません"))
    print("  Codex: " + text)


def print_codex_switch_note(prov: str, name: str) -> None:
    if prov == "antigravity":
        print(agy_switch_note())
        return
    if prov != "codex":
        return
    note = codex_switch_note(name)
    if note:
        print(note)


def _record_ts(line: str) -> float | None:
    """セッション JSONL の 1 行から時刻を取る。壊れた行は None。"""
    try:
        return parse_iso(json.loads(line).get("timestamp"))
    except (json.JSONDecodeError, AttributeError):
        return None


def codex_foreign_resets(slug: str) -> set:
    """slug 以外の Codex アカウントで観測済みの枠リセット時刻（秒）。

    枠のリセット時刻はアカウントごとに違うので、秒まで一致する記録は同じ
    アカウントのもの。切替前から動いている codex プロセス（Codex Desktop や
    開きっぱなしの TUI）は、切替後に新しいスレッドを作っても起動時の
    アカウントで書き続ける。それを現用アカウントの数値として読まないための鍵。
    自分の記録にもある時刻は除く（過去の誤帰属で他アカウントに残った自分の
    時刻で、自分の記録まで捨てないように）。
    """
    own = {int(w["resets_at"]) for w in (known_limits(slug) or {}).get("windows") or [] if w.get("resets_at")}
    out = set()
    for a in accounts_of("codex"):
        if a["slug"] == slug:
            continue
        for w in (known_limits(a["slug"]) or {}).get("windows") or []:
            if w.get("resets_at") and int(w["resets_at"]) not in own:
                out.add(int(w["resets_at"]))
    return out


def codex_live_limits(max_files: int = 20, only_after: float = None,
                      exclude_resets: set = None) -> dict | None:
    """Codex の利用状況をセッション JSONL から拾う。

    各ターンの rate_limits を ~/.codex/sessions/**/*.jsonl から読む。
    表示用の古い記録は別途 app-server で更新する。ここはローカル記録だけを扱う。

    注意点:
      - limit_id が "codex" 以外（期間限定モデルの Spark 枠など）は別枠なので除外する
      - 記録は「そのセッションを始めたとき」にログインしていたアカウントのもの。
        codex は起動時に読んだ認証を持ち続けるので、切替前に始まったセッションは
        切替後も前のアカウントの残量を書き続ける（切替後 8 分経っても書いていた）。
        切替時刻より後に始まったセッションの記録だけを信用する
      - それでも、切替前から動いているプロセスが切替後に作った新しいスレッドは
        見分けられない。exclude_resets（他アカウントで観測済みのリセット時刻）に
        一致する記録は、そのアカウントの数値なので読まない
    """
    if not os.path.isdir(CODEX_SESSIONS_DIR):
        return None
    files = []
    for root, _dirs, names in os.walk(CODEX_SESSIONS_DIR):
        for n in names:
            if not n.endswith(".jsonl"):
                continue
            p = os.path.join(root, n)
            try:
                files.append((os.stat(p).st_mtime, p))
            except OSError:
                pass
    files.sort(reverse=True)

    best = None
    for _mt, p in files[:max_files]:
        try:
            with open(p, errors="replace", encoding="utf-8") as f:
                started = None
                for line in f:
                    if started is None:
                        # 先頭行の時刻＝セッション開始。切替前に始まっていれば、
                        # 以降の行がいつ書かれたものでも前のアカウントの数値
                        started = _record_ts(line) or 0
                        if only_after and started and started <= only_after:
                            break
                    if '"rate_limits"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    rl = ((d.get("payload") or {}).get("rate_limits")) or {}
                    if (rl.get("limit_id") or "codex") != "codex":
                        continue          # Spark 等の期間限定枠は別勘定
                    if not (rl.get("primary") or {}).get("used_percent") is not None:
                        continue
                    ts = parse_iso(d.get("timestamp")) or 0
                    if only_after and ts <= only_after:
                        continue          # 装填切替より前の記録＝別アカウントの数値
                    if now() - ts > 7 * 24 * 3600:
                        continue
                    if exclude_resets and any(
                            int((rl.get(k) or {}).get("resets_at") or 0) in exclude_resets
                            for k in ("primary", "secondary")):
                        continue          # 他アカウントの枠＝古いプロセスが書いた別アカウントの数値
                    if best is None or ts > best["ts"]:
                        best = {"ts": ts, "rl": rl}
        except OSError:
            continue

    if not best:
        return None
    rl = best["rl"]
    out = {"ts": best["ts"], "plan": rl.get("plan_type"),
           "reached": rl.get("rate_limit_reached_type"), "windows": []}
    for key in ("primary", "secondary"):
        b = rl.get(key)
        if not b or b.get("used_percent") is None:
            continue
        wm = b.get("window_minutes") or 0
        out["windows"].append({
            "key": key,
            "pct": b.get("used_percent"),
            "window_minutes": wm,
            "label": (f"{wm // 60}h window" if wm < 10080 else f"{wm // 1440}d window") if LANG == "en"
                     else (f"{wm // 60}時間枠" if wm < 10080 else f"{wm // 1440}日枠"),
            "resets_at": b.get("resets_at"),
        })
    return out


def codex_worst(only_after: float = None) -> dict | None:
    """Codex の現用アカウントの、最も逼迫している枠を返す。"""
    cur = get_current("codex")
    lim = codex_live_limits(only_after=only_after,
                            exclude_resets=codex_foreign_resets(cur) if cur else None)
    if not lim or not lim["windows"]:
        return None
    w = max(lim["windows"], key=lambda x: x["pct"])
    return {**w, "plan": lim.get("plan"), "reached": lim.get("reached"), "ts": lim["ts"]}


CODEX_LIMITS_TMP_PREFIX = "mag-codex-limits-"


def _stop_process_group(proc) -> None:
    """start_new_session で起こしたプロセスを、その子プロセスごと止める。

    新しいセッションの先頭なので、プロセスグループの番号は本体の PID と同じ。本体が先に
    終わっても、グループに残った子プロセス（git など）へは同じ番号で届く。
    """
    def send(kill: bool) -> None:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill() if kill else proc.terminate()
        if not IS_WINDOWS:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL if kill else signal.SIGTERM)

    send(False)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        send(True)
        proc.wait()
        return
    if not IS_WINDOWS:
        time.sleep(0.2)            # 子プロセスが SIGTERM で終わるのを少し待ち、残っていれば止める
        send(True)


def codex_sweep_temp_homes(older_than: float = 600.0) -> None:
    """消せずに残った、残量を読むための一時ホームを消す（作ってから 10 分以上たったもの）。"""
    base = tempfile.gettempdir()
    with contextlib.suppress(OSError):
        for name in os.listdir(base):
            path = os.path.join(base, name)
            if not name.startswith(CODEX_LIMITS_TMP_PREFIX) or not os.path.isdir(path):
                continue
            with contextlib.suppress(OSError):
                if now() - os.stat(path).st_mtime >= older_than:
                    shutil.rmtree(path, ignore_errors=True)


def codex_rate_limits(auth: dict, timeout: float = 15) -> dict:
    """Read account limits without inference or rotating shared credentials."""
    import tempfile
    tok = auth.get("tokens") or {}
    ident = codex_identity(auth)
    account_id = tok.get("account_id") or ident.get("account_id")
    if not tok.get("access_token") or not account_id:
        return {"error": T("no usable Codex sign-in; log in again",
                           "Codex の認証情報がありません。再ログインしてください")}

    # External-token login keeps the running Codex session's refresh token intact.
    # The temporary home has neither user config/MCP servers nor stored credentials.
    # codex app-server は起動するとすぐ、裏でプラグインを一時ホームの .tmp/plugins-clone-* へ
    # 取り込み始める（git）。止めた後もその子プロセスが書き続けると、一時ホームを消せずに
    # 「Directory not empty」が残量の代わりに表示されていた（2026-12-12）。子プロセスごと止め、
    # 消せなかった一時ホームは結果に影響させずに残す（後で掃除する）。
    codex_sweep_temp_homes()
    with tempfile.TemporaryDirectory(prefix=CODEX_LIMITS_TMP_PREFIX, ignore_cleanup_errors=True) as home:
        proc = None
        reader = None
        try:
            proc = subprocess.Popen(
                [find_codex_bin(), "app-server"],
                env={**os.environ, "CODEX_HOME": home}, cwd=home,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                **({"creationflags": 0x00000200} if IS_WINDOWS else {"start_new_session": True}))
            messages = queue.Queue()
            deadline = time.monotonic() + timeout

            def read_messages():
                try:
                    for line in proc.stdout:
                        try:
                            messages.put(json.loads(line))
                        except ValueError:
                            continue
                finally:
                    messages.put(None)

            reader = threading.Thread(target=read_messages, daemon=True)
            reader.start()

            def rpc(request_id, method, params):
                proc.stdin.write(json.dumps({"id": request_id, "method": method,
                                             "params": params}) + "\n")
                proc.stdin.flush()
                while True:
                    msg = messages.get(timeout=max(0.001, deadline - time.monotonic()))
                    if msg is None:
                        raise OSError("app-server exited")
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("method") == "account/chatgptAuthTokens/refresh":
                        # Never refresh a token behind the running client's back.
                        raise PermissionError()
                    if msg.get("id") == request_id and "method" not in msg:
                        if "error" in msg:
                            raise OSError("app-server request failed")
                        return msg.get("result") or {}
                    if time.monotonic() >= deadline:
                        raise queue.Empty()

            rpc(1, "initialize", {"clientInfo": {"name": "magazine", "version": VERSION},
                                  "capabilities": {"experimentalApi": True}})
            rpc(2, "account/login/start", {
                "type": "chatgptAuthTokens", "accessToken": tok["access_token"],
                "chatgptAccountId": account_id, "chatgptPlanType": ident.get("plan")})
            result = rpc(3, "account/rateLimits/read", {})
            buckets = result.get("rateLimitsByLimitId")
            rl = (buckets.get("codex") or {}) if buckets is not None else result.get("rateLimits") or {}
            if rl.get("limitId") not in (None, "codex"):
                rl = {}
            wins = []
            for key in ("primary", "secondary"):
                window = rl.get(key) or {}
                pct = window.get("usedPercent")
                if pct is None:
                    continue
                wm = window.get("windowDurationMins") or 0
                wins.append({"key": key, "pct": pct, "window_minutes": wm,
                             "resets_at": window.get("resetsAt"),
                             "label": (f"{wm // 60}h window" if wm < 10080 else f"{wm // 1440}d window")
                             if LANG == "en" else (f"{wm // 60}時間枠" if wm < 10080 else f"{wm // 1440}日枠")})
            if not wins:
                raise ValueError("no account-wide usage")
            return {"windows": wins, "ts": now(), "plan": rl.get("planType"),
                    "reached": rl.get("rateLimitReachedType")}
        except PermissionError:
            return {"error": T("Codex sign-in needs renewal; log in again",
                               "Codex の認証を更新できません。再ログインしてください")}
        except (OSError, ValueError, TypeError, AttributeError, queue.Empty):
            return {"error": T("could not read current usage; retry with mag limits --refresh",
                               "現在の残量を取得できませんでした。mag limits --refresh で再試行できます")}
        finally:
            if proc is not None:
                _stop_process_group(proc)
                if reader is not None:
                    reader.join(timeout=2)
                proc.stdin.close()
                proc.stdout.close()


def codex_probe(slug: str, timeout: int = 15) -> dict | None:
    """Read this account's limits without spending an inference request."""
    auth = codex_stored_auth(slug) or {}
    live = codex_live_auth() or {}
    stored_id = (auth.get("tokens") or {}).get("account_id") or codex_identity(auth).get("account_id")
    live_id = (live.get("tokens") or {}).get("account_id") or codex_identity(live).get("account_id")
    if stored_id and stored_id == live_id:
        if (parse_iso(live.get("last_refresh")) or 0) > (parse_iso(auth.get("last_refresh")) or 0):
            auth = live
    return codex_rate_limits(auth, timeout=timeout)


def find_codex_bin() -> str:
    for c in (os.environ.get("CODEX_BIN"), shutil.which("codex"),
              os.path.expanduser("~/.local/bin/codex"), "/opt/homebrew/bin/codex"):
        if c and os.path.exists(c):
            return c
    return "codex"


def find_claude_bin() -> str:
    """launchd 常駐（mag watch）の PATH は狭いので claude 本体を明示的に探す。"""
    for c in (
        os.environ.get("CLAUDE_BIN"),
        shutil.which("claude"),
        os.path.expanduser("~/.local/bin/claude"),
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
    ):
        if c and os.path.exists(c):
            return c
    return "claude"


# ── Antigravity CLI (agy) ───────────────────────────────────────────────
# agy はログインを macOS キーチェーンの service="gemini" / account="antigravity" に置く。
# 形式は zalando/go-keyring の "go-keyring-base64:" + base64(JSON) で、中身は
# {"token": {access_token, refresh_token, expiry, ...}, "auth_method", "id_token_email"}。
# agy はこの項目を /usr/bin/security 経由で読み書きするので、magazine も同じ道具で
# 読み書きすれば確認ダイアログは出ない。
#
# Google の refresh token は更新しても変わらない（Anthropic / OpenAI と違って回らない）。
# 保管庫のコピーは、使用中に agy がアクセストークンを更新しても失効しない。
#
# 使用量は `agy -p /usage --output-format json` で読む（推論を走らせず枠も消費しない）。
# 読めるのはログイン中のアカウントの分だけなので、他のアカウントは使用中だったときの
# 記録を出す。ログイン情報が無いと agy はブラウザで Google のログインを開くので、
# magazine から起動するときはログイン済みであることを確かめ、さらにブラウザを開く
# コマンドを何もしないものに差し替える（勝手にログイン画面を出さないため）。
AGY_LIVE_SERVICE = "gemini"
AGY_LIVE_ACCOUNT = "antigravity"
AGY_MAG_SERVICE = "claude-magazine-antigravity"
AGY_KEYRING_PREFIX = "go-keyring-base64:"
AGY_USAGE_TTL = 60.0            # この秒数以内の記録があれば agy を起動し直さない
AGY_USAGE_TIMEOUT = 45.0
AGY_SETTINGS_PATH = os.path.join(HOME, ".gemini", "antigravity-cli", "settings.json")


def find_agy_bin() -> str:
    for c in (os.environ.get("AGY_BIN"), shutil.which("agy"), os.path.expanduser("~/.local/bin/agy"),
              "/opt/homebrew/bin/agy", "/usr/local/bin/agy"):
        if c and os.path.exists(c):
            return c
    return "agy"


def agy_decode(raw: str) -> dict | None:
    """キーチェーンの値（go-keyring 形式、または素の JSON）を dict にする。"""
    raw = (raw or "").strip()
    try:
        if raw.startswith(AGY_KEYRING_PREFIX):
            raw = base64.b64decode(raw[len(AGY_KEYRING_PREFIX):]).decode("utf-8")
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def agy_encode(cred: dict) -> str:
    body = json.dumps(cred, separators=(",", ":")).encode("utf-8")
    return AGY_KEYRING_PREFIX + base64.b64encode(body).decode("ascii")


def agy_refresh_token(cred: dict | None) -> str | None:
    return ((cred or {}).get("token") or {}).get("refresh_token")


def agy_identity(cred: dict) -> dict:
    email = (cred or {}).get("id_token_email")
    if not email:
        email = jwt_claims(((cred or {}).get("token") or {}).get("id_token") or "").get("email")
    return {"email": email or "unknown", "auth_method": (cred or {}).get("auth_method")}


def agy_live_auth() -> dict | None:
    """agy が今使っているログイン。macOS 以外（保存先が未確認）では None。"""
    if not use_keychain():
        return None
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", AGY_LIVE_SERVICE,
                            "-a", AGY_LIVE_ACCOUNT, "-w"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return agy_decode(r.stdout) if r.returncode == 0 else None


def agy_write_live(cred: dict) -> None:
    r = subprocess.run(["security", "add-generic-password", "-U", "-s", AGY_LIVE_SERVICE,
                        "-a", AGY_LIVE_ACCOUNT, "-w", agy_encode(cred)],
                       capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise RuntimeError(T(f"keychain write failed: {r.stderr.strip()}",
                             f"キーチェーンへの書き込みに失敗: {r.stderr.strip()}"))


def agy_install_auth(cred: dict) -> None:
    """agy のログインを差し替える。書いた内容を読み戻して確かめ、違えば元へ戻す。"""
    if not agy_refresh_token(cred):
        raise RuntimeError(T("The Antigravity credential to activate is malformed",
                             "有効化しようとした Antigravity の認証情報が壊れています"))
    if not use_keychain():
        raise RuntimeError(T("Antigravity switching is only supported on macOS for now",
                             "Antigravity の切り替えは今のところ macOS のみ対応です"))
    before = agy_live_auth()
    agy_write_live(cred)
    if agy_refresh_token(agy_live_auth()) != agy_refresh_token(cred):
        if before:
            agy_write_live(before)
        raise RuntimeError(T("Antigravity credential write-back check failed (rolled back)",
                             "Antigravity 認証の書き戻し確認に失敗（元に戻しました）"))


def agy_stored_auth(slug: str) -> dict | None:
    return kc_read(AGY_MAG_SERVICE, slug)


def agy_store_auth(slug: str, cred: dict) -> None:
    kc_write(AGY_MAG_SERVICE, slug, cred)


def agy_sync_live() -> str | None:
    """agy が今ログインしているアカウントの slug（未登録なら None）。

    同じ refresh token を持つ弾がそれ。agy で同じアカウントにログインし直すと
    refresh token が変わるので、そのときはメールで突き合わせて保管庫を最新にする。
    """
    if not accounts_of("antigravity"):
        return None
    live = agy_live_auth()
    rt = agy_refresh_token(live)
    if not rt:
        return None
    accs = accounts_of("antigravity")
    for a in accs:
        if agy_refresh_token(agy_stored_auth(a["slug"])) == rt:
            return a["slug"]
    email = (agy_identity(live)["email"] or "").lower()
    for a in accs:
        if email and email != "unknown" and (a.get("email") or "").lower() == email:
            agy_store_auth(a["slug"], live)
            log(f"sync[antigravity]: {a['slug']} の保管トークンを agy の最新ログインに更新")
            return a["slug"]
    return None


def agy_quiet_env() -> dict:
    """ブラウザを開けない状態で agy を起動するための環境変数。

    agy はログイン情報が見つからないと `open <URL>` で Google のログインを開く。
    PATH の先頭に何もしない open / xdg-open を置き、勝手に画面が出ないようにする。
    """
    d = os.path.join(ROOT, "agy-noopen")
    for name in ("open", "xdg-open"):
        path = os.path.join(d, name)
        if not os.path.exists(path):
            os.makedirs(d, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n# magazine: agy からブラウザを開かせない\nexit 0\n")
            os.chmod(path, 0o755)
    env = dict(os.environ)
    env["PATH"] = d + os.pathsep + env.get("PATH", "")
    env["BROWSER"] = "true"
    return env


def agy_group_label(name: str) -> str:
    n = (name or "").strip()
    low = n.lower()
    if low == "gemini models":
        return "Gemini"
    if low.startswith("claude and gpt"):
        return "Claude/GPT"
    return re.sub(r"\s+models$", "", n, flags=re.I) or "?"


def agy_windows(groups: list) -> list:
    """/usage の groups を magazine の枠（使用率 %）の並びにする。"""
    out = []
    for g in groups or []:
        for b in (g or {}).get("buckets") or []:
            frac = b.get("remaining_fraction")
            if frac is None:
                continue
            win = b.get("window") or ""
            wl = {"5h": T("5-hour", "5時間"), "weekly": T("weekly", "週次")}.get(win, win or b.get("name") or "?")
            used = max(0.0, min(100.0, (1.0 - float(frac)) * 100.0))
            out.append({"label": f"{agy_group_label(g.get('name'))} {wl}", "pct": round(used, 1),
                        "resets_at": parse_iso(b.get("reset_time")),
                        "kind": {"5h": "five_hour", "weekly": "seven_day"}.get(win),
                        "group": g.get("name"), "models": g.get("description") or ""})
    return out


def agy_fetch_usage(timeout: float = AGY_USAGE_TIMEOUT) -> dict:
    """ログイン中のアカウントの使用量を agy に聞く。"""
    res = {"windows": [], "error": None}
    if not agy_refresh_token(agy_live_auth()):
        # ログイン情報が無いまま起動すると agy がログイン画面を開こうとする
        res["error"] = T("agy is not signed in — run `agy` and sign in",
                         "agy にログインしていません — `agy` を起動してログインしてください")
        res["signed_out"] = True
        return res
    cwd = os.path.dirname(AGY_SETTINGS_PATH)
    try:
        r = subprocess.run([find_agy_bin(), "-p", "/usage", "--output-format", "json"],
                           cwd=cwd if os.path.isdir(cwd) else HOME, env=agy_quiet_env(),
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        res["error"] = T("agy not found", "agy が見つかりません")
        return res
    except subprocess.TimeoutExpired:
        res["error"] = T("agy did not answer in time", "agy が時間内に応答しませんでした")
        return res
    except OSError as e:
        res["error"] = str(e)[:80]
        return res
    data = None
    for line in reversed((r.stdout or "").strip().splitlines()):
        try:
            data = json.loads(line)
            break
        except ValueError:
            continue
    if not isinstance(data, dict):
        res["error"] = T("could not read agy's usage output", "agy の使用量の出力を読めませんでした")
        return res
    if data.get("status") != "SUCCESS":
        err = str(data.get("error") or "")
        if "authentic" in err.lower():
            res["error"] = T("agy needs you to sign in again — run `agy` and sign in",
                             "agy のログインが切れています — `agy` を起動してログインし直してください")
            res["signed_out"] = True
        else:
            res["error"] = err[:80] or T("agy returned an error", "agy がエラーを返しました")
        return res
    groups = ((data.get("command") or {}).get("data") or {}).get("groups") or []
    res["windows"] = agy_windows(groups)
    res["ts"] = now()
    if not res["windows"]:
        res["error"] = T("agy reported no usage windows", "agy が使用量の枠を返しませんでした")
    return res


def agy_usage_snapshot(slug: str, refresh: bool = False, live_slug: str | None = "?") -> dict:
    """表示用の残量。ログイン中のアカウントなら実測し、それ以外は前回の記録を出す。"""
    row = {"windows": [], "note": None}
    if live_slug == "?":
        live_slug = agy_sync_live()
    old = known_limits(slug)
    if live_slug == slug:
        if (not refresh and old and old.get("windows")
                and now() - (old.get("ts") or 0) < AGY_USAGE_TTL):
            row.update({"windows": old["windows"], "observed_ts": old.get("ts")})
            return row
        u = agy_fetch_usage()
        if u["windows"]:
            row.update({"windows": u["windows"], "observed_ts": u["ts"]})
            record_limits(slug, {"windows": u["windows"], "ts": u["ts"]})
            return row
        row["note"] = u.get("error")
    elif not old:
        row["note"] = T("never observed — usage is recorded while this account is signed in to agy",
                        "未観測 — agy でこのアカウントを使っている間に記録します")
        return row
    else:
        row["note"] = T("not signed in to agy now; showing the last reading",
                        "今は agy で使っていないため、前回の記録を表示")
    if old and old.get("windows"):
        row["windows"] = old["windows"]
        row["stale_ts"] = old.get("ts")
    return row


def agy_active_model() -> str:
    """agy の設定で選ばれているモデル名（"Gemini 4 Neon (High)" → "gemini 4 neon"）。"""
    model = str((read_json(AGY_SETTINGS_PATH, {}) or {}).get("model") or "")
    return re.sub(r"\s*\(.*\)\s*$", "", model).strip().lower()


def agy_relevant_windows(windows: list, model: str | None = None) -> list:
    """自動切替の判定に使う枠。選んでいるモデルの属するグループに絞る。

    グループは別勘定（Gemini を使い切っても Claude/GPT は使える）なので、
    使っていないグループが満杯でも切り替えない。モデルが分からなければ全部を見る。
    """
    model = agy_active_model() if model is None else model
    if model:
        mine = [w for w in windows if model in (w.get("models") or "").lower()
                or model in (w.get("group") or "").lower()]
        if mine:
            return mine
    return list(windows)


def agy_switch_note() -> str:
    return T("  agy sessions that are already open keep the old sign-in; start agy again to use this account.",
             "  起動中の agy は前のログインのままです。agy を起動し直すとこのアカウントで動きます。")


def agy_watch_tick(threshold: float) -> None:
    """mag watch から定期的に呼ぶ。選んでいるモデルの枠が閾値に達したら次へ移る。"""
    if not accounts_of("antigravity"):
        return
    cur = agy_sync_live()
    if not cur:
        return
    if get_current("antigravity") != cur:
        set_current("antigravity", cur)
    snap = agy_usage_snapshot(cur, refresh=True, live_slug=cur)
    rel = [w for w in agy_relevant_windows(snap["windows"]) if w.get("pct") is not None]
    if not rel or snap.get("stale_ts"):
        return
    worst = max(rel, key=lambda w: w["pct"])
    if worst["pct"] < usage_threshold(cur, threshold, "antigravity") or not has_spare(cur, "antigravity"):
        return
    set_cooldown(cur, worst.get("kind"), worst.get("resets_at"))
    nxt, _r = next_slug(cur, probe_all=False, provider="antigravity")
    if nxt and do_load(nxt, f"antigravity {worst['label']} {worst['pct']:.0f}%"):
        lbl = label_of(nxt)
        log(f"hotswap[antigravity]: {cur} → {nxt} ({worst['label']} {worst['pct']:.0f}%)")
        notify("🔫 claude-magazine", f"Antigravity {worst['label']} {worst['pct']:.0f}% → {lbl} に切り替え"
                                     "（起動中の agy は再起動で反映）")


def _agy_watch_safe(threshold: float) -> None:
    try:
        agy_watch_tick(threshold)
    except Exception as e:
        log(f"watch[antigravity] error: {e}")


def _agy_find_cred(obj, depth: int = 0) -> dict | None:
    if depth > 6:
        return None
    if isinstance(obj, dict):
        tok = obj.get("token")
        if isinstance(tok, dict) and tok.get("refresh_token"):
            return obj
        if obj.get("refresh_token") and obj.get("access_token"):
            return {"token": obj}
        for v in obj.values():
            hit = _agy_find_cred(v, depth + 1)
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = _agy_find_cred(v, depth + 1)
            if hit:
                return hit
    return None


def collect_isolated_agy(home: str) -> tuple[dict | None, dict | None, str | None]:
    """使い捨て HOME でのログイン結果を探す。

    SSH 接続中と判断した agy は、キーチェーンではなく HOME 配下のファイルに
    ログインを保存する。ファイル名は公開されていないので、refresh token を持つ
    JSON（go-keyring 形式を含む）を探して拾う。
    """
    found = []
    for root, _dirs, files in os.walk(home):
        for name in files:
            path = os.path.join(root, name)
            try:
                if os.path.getsize(path) > 2 * 1024 * 1024:
                    continue
                with open(path, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                continue
            if "refresh_token" not in text and AGY_KEYRING_PREFIX not in text:
                continue
            data = agy_decode(text)
            if data is None and AGY_KEYRING_PREFIX in text:
                m = re.search(re.escape(AGY_KEYRING_PREFIX) + r"[A-Za-z0-9+/=]+", text)
                data = agy_decode(m.group(0)) if m else None
            cred = _agy_find_cred(data) if data is not None else None
            if cred:
                found.append((os.path.relpath(path, home), cred))
    if not found:
        return None, None, T("no credential was produced (login cancelled, or agy stored it somewhere magazine does not know)",
                             "認証情報が得られませんでした（ログイン中止、または agy の保存先が magazine の想定と違う）")
    rel, cred = found[0]
    log(f"login[antigravity]: 使い捨て HOME の {rel} から認証情報を回収")
    cred = dict(cred)
    ident = agy_identity(cred)
    if ident["email"] == "unknown":
        return None, None, T("could not determine the email of the account you signed in to",
                             "ログインしたアカウントのメールを特定できませんでした")
    cred.setdefault("id_token_email", ident["email"])
    cred.setdefault("auth_method", "consumer")
    return cred, agy_identity(cred), None


def auth_status() -> dict:
    """`claude auth status` の内容。claude が無い環境では空を返す。

    （この値はプロフィールのキャッシュなので、現用アカウントの判定には使わない）
    """
    try:
        r = subprocess.run([find_claude_bin(), "auth", "status", "--json"],
                           capture_output=True, text=True, timeout=20)
        return json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}


# ── 弾倉ロジック ────────────────────────────────────────────────────────
def provider_of(a: dict) -> str:
    """provider 未設定の既存エントリは claude 扱い（後方互換）。"""
    return a.get("provider") or "claude"


def accounts_of(provider: str) -> list:
    return [a for a in accounts() if provider_of(a) == provider]


def get_current(provider: str) -> str | None:
    s = state()
    cur = s.get("current")
    if isinstance(cur, dict):
        return cur.get(provider)
    # 旧形式（文字列＝claude のスラグ）からの移行
    return cur if provider == "claude" else None


def set_current(provider: str, slug: str, *, manual: bool = False) -> None:
    with edit_state() as s:
        cur = s.get("current")
        if not isinstance(cur, dict):
            cur = {"claude": cur} if cur else {}
        # Reaffirming the same selection must not discard its active session readings.
        if not manual or cur.get(provider) != slug:
            s.setdefault("last_switch_by", {})[provider] = now()
            s["last_switch"] = now()
        cur[provider] = slug
        s["current"] = cur
        selected = s.setdefault("manual_selection", {})
        if manual:
            selected[provider] = slug
            # The server drops the choice once the account runs out, judged on readings taken after this.
            s.setdefault("manual_since", {})[provider] = now()
            # A deliberate retry supersedes an earlier (possibly preventive) cooldown.
            s.setdefault("cooldowns", {}).pop(slug, None)
        else:
            selected.pop(provider, None)


def manually_selected(slug: str | None, provider: str = "claude") -> bool:
    return bool(slug and get_current(provider) == slug
                and (state().get("manual_selection") or {}).get(provider) == slug)


def usage_threshold(slug: str | None, default: float, provider: str = "claude") -> float:
    """An explicit `mag use` keeps the selected account until it is fully used."""
    return 100.0 if manually_selected(slug, provider) else default


def find_account(slug: str) -> dict | None:
    return next((a for a in accounts() if a["slug"] == slug), None)


# ── メインアカウント ─────────────────────────────────────────────────────
# Artifact・会話履歴・定期実行など、アカウントに紐づいて残るものは、使った
# アカウントごとに散らばる。provider ごとに 1 つ「メイン」を決めておき、
# 予備に移っても使えるようになり次第メインへ戻す。メインの印はアカウントの
# 登録情報に持たせる（改名・削除にそのまま追従させるため）。
def main_slug(provider: str = "claude") -> str | None:
    return next((a["slug"] for a in accounts_of(provider) if a.get("main")), None)


def set_main(slug: str | None, provider: str) -> None:
    accs = accounts()
    for a in accs:
        if provider_of(a) != provider:
            continue
        if a["slug"] == slug:
            a["main"] = True
        else:
            a.pop("main", None)
    save_accounts(accs)


def main_mark(slug: str) -> str:
    return T(" ★ main", " ★ メイン") if (find_account(slug) or {}).get("main") else ""


# ── 表示名（alias）────────────────────────────────────────────────────────
# slug は Keychain / state のキーとして内部でだけ使う。ユーザーが打つのも
# 画面に出るのも label（alias）と、どのアカウントかを示すメールだけ。
def display(a: dict | None) -> str:
    if not a:
        return "?"
    return a.get("label") or a["slug"]


def label_of(slug: str | None) -> str:
    return display(find_account(slug)) if slug else "?"


def describe(a: dict | None) -> str:
    """一覧・確認メッセージ用: `alias (email)`。"""
    if not a:
        return "?"
    email = a.get("email")
    return f"{display(a)} ({email})" if email and email != display(a) else display(a)


def label_taken_by(label: str, accs: list, except_slug: str | None = None) -> dict | None:
    """同じ alias（大文字小文字は区別しない）を持つ別アカウントを返す。"""
    n = (label or "").strip().lower()
    return next((a for a in accs
                 if a["slug"] != except_slug and (a.get("label") or "").strip().lower() == n), None)


# コマンドの一部として読む語。alias にすると `mag main clear` などと区別できない
RESERVED_ALIASES = ("clear",)


def alias_reserved_error(label: str) -> str | None:
    if (label or "").strip().lower() in RESERVED_ALIASES:
        return T(f"'{label}' is reserved by magazine — pick another alias",
                 f"'{label}' は magazine が予約している語なので alias にできません — 別名にしてください")
    return None


def label_conflict_error(label: str, accs: list, except_slug: str | None = None) -> str | None:
    if err := alias_reserved_error(label):
        return err
    other = label_taken_by(label, accs, except_slug)
    if not other:
        return None
    return T(f"alias '{label}' is already used by {describe(other)} — pick another, or `mag rename` that one first",
             f"alias '{label}' は {describe(other)} が使用中です — 別名にするか、先に `mag rename` で変えてください")


PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"


def identify_claude_token(token: str) -> str | None:
    """アクセストークンから所有者のメールを引く（結果は state にキャッシュ）。"""
    key = token[-16:]
    cache = (state().get("profile_cache") or {})
    hit = cache.get(key)
    if hit and now() - hit.get("ts", 0) < 24 * 3600:
        return hit.get("email")
    try:
        d = http_json(PROFILE_URL, token=token)
    except Exception:
        return None
    email = ((d or {}).get("account") or {}).get("email")
    if email:
        with edit_state() as s:
            s.setdefault("profile_cache", {})[key] = {"email": email, "ts": now()}
    return email


def sync_live_credentials() -> str | None:
    """現用スロットの最新トークンを、対応する弾の保管庫へ書き戻す。

    Anthropic は refresh token をローテーションする。登録時のスナップショットを
    抱えたままだと、本体がトークンを更新した瞬間に保管庫側が失効して
    「いざ切り替えたら 401」になる。現用の弾は使われるたびに新しくなるので、
    見かけたら保管庫を追従させる。
    """
    live = current_oauth() or {}
    lrt, lat = live.get("refreshToken"), live.get("accessToken")
    if not lrt or not lat:
        return None
    # すでに一致している弾があるなら何もしなくてよい
    for a in accounts_of("claude"):
        if (stored_oauth(a["slug"]) or {}).get("refreshToken") == lrt:
            return a["slug"]
    email = identify_claude_token(lat)
    if not email:
        # 保管庫が現用より古いのに、持ち主を確認できない（圏外など）。
        # このまま切り替えると古いトークンを掴むので、気づけるように残す。
        with edit_state() as s:
            if now() - float(s.get("sync_warned_at") or 0) > 600:
                s["sync_warned_at"] = now()
                log("sync: 現用トークンの持ち主を確認できず、保管庫が古いままです（圏外?）")
        return None
    for a in accounts_of("claude"):
        if (a.get("email") or "").lower() == email.lower():
            store_oauth(a["slug"], live)
            log(f"sync: {a['slug']} の保管トークンを現用の最新版に更新（rotation 追従）")
            return a["slug"]
    return None


def reconcile_current() -> dict:
    """実際に入っている弾を見て state を実態に合わせる。

    `claude auth login` / `codex login` を手で叩くと弾倉の外から現用スロットが
    変わる。state を信じたまま巡回すると誤ったアカウントを飛ばすので、
    保管してある refresh_token と突き合わせて現在弾を復元する。
    """
    fixed = {}
    if server_enabled():
        return fixed              # サーバーは自分のログインを持たない（枠はリクエストごとに選ぶ）
    sync_live_credentials()   # rotation で保管庫が古びるのを先に埋める
    # スロットの読み取りから現在弾の書き換えまでを、切り替え（do_load）と排他にする。
    # 切り替えの途中で古いスロットを読むと、選んだばかりの弾を前の弾へ書き戻してしまう。
    with claude_switch_lock():
        # 中継中は本体のログインが常にメインなので、そこから「使っている枠」は分からない
        live = None if relay_enabled() else (current_oauth() or {}).get("refreshToken")
        if live:
            for a in accounts_of("claude"):
                st = stored_oauth(a["slug"]) or {}
                if st.get("refreshToken") == live and get_current("claude") != a["slug"]:
                    set_current("claude", a["slug"])
                    fixed["claude"] = a["slug"]
                    log(f"reconcile: claude の現在弾を {a['slug']} に修正")
                    break

    matched = codex_sync_live()   # codex も rotation で保管庫が古びる
    if matched and get_current("codex") != matched and not codex_relay_enabled():
        set_current("codex", matched)
        fixed["codex"] = matched
        log(f"reconcile: codex の現在弾を {matched} に修正")

    matched = agy_sync_live()
    if matched and get_current("antigravity") != matched:
        set_current("antigravity", matched)
        fixed["antigravity"] = matched
        log(f"reconcile: antigravity の現在弾を {matched} に修正")
    return fixed


def cooldown_left(slug: str, s: dict = None) -> float:
    s = s or state()
    cd = (s.get("cooldowns") or {}).get(slug)
    if not cd:
        return 0.0
    return max(0.0, float(cd.get("until", 0)) - now())


def set_cooldown(slug: str, kind: str | None, resets_at: float | None) -> None:
    cfg = config()
    # Claude のサブスクには 5 時間枠がもう無い（usage API の five_hour は null）。
    # どの枠に当たったか分からないときは「不明」として扱い、5 時間後に見直す
    # （週次と決めつけて 7 日間外すより、早めに再確認する方が損が小さい）。
    kind = kind or "unknown"
    if not resets_at:
        span = cfg.get(f"fallback_cooldown_{kind}") or cfg["fallback_cooldown_five_hour"]
        resets_at = now() + span
    with edit_state() as s:
        s.setdefault("cooldowns", {})[slug] = {
            "until": resets_at, "kind": kind, "set_at": now(),
        }
    log(f"cooldown: {slug} kind={kind} until={datetime.fromtimestamp(resets_at):%m/%d %H:%M}")


def clear_expired_cooldowns() -> None:
    with edit_state() as s:
        cds = s.get("cooldowns") or {}
        live = {k: v for k, v in cds.items() if float(v.get("until", 0)) > now()}
        if len(live) != len(cds):
            s["cooldowns"] = live


# ── 長期トークン（`claude setup-token` で発行する 1 年もののトークン） ──
# ブラウザでのログインは、ログインした時点で決まる終了日（約 1 か月）を過ぎると更新できなくなる。
# 長期トークンは更新用トークンを持たず、そのかわり 1 年使える。会話（user:inference）専用で、
# 使用量 API（user:profile が要る）は読めないので、残量は会話の応答ヘッダーで読む。
LONG_TOKEN_DAYS = 365
LONG_TOKEN_RE = re.compile(r"sk-ant-oat01-[A-Za-z0-9_-]{20,}")
LONG_PROBE_EVERY = 1800.0       # 会話が無い間、残量を確かめに 1 トークンだけ送る間隔
LONG_PROBE_MODEL = "claude-haiku-4-5"
MESSAGES_URL = "https://api.anthropic.com/v1/messages?beta=true"


def is_long_lived(oauth: dict | None) -> bool:
    return bool(oauth) and bool(oauth.get("longLived"))


def long_token_oauth(token: str) -> dict:
    t = now()
    return {"accessToken": token, "expiresAt": int((t + LONG_TOKEN_DAYS * 86400) * 1000),
            "scopes": ["user:inference"], "longLived": True, "issuedAt": int(t * 1000)}


def inference_probe(token: str, timeout: float = 30.0, model: str | None = None,
                    ua: str | None = None) -> tuple[int, dict]:
    """1 トークンだけの会話を送り、(HTTP status, 小文字のヘッダー) を返す。届かなければ OSError。

    新しいモデルは古い Claude Code の名乗りを 400 で断るので、モデル別の枠を測るときは
    そのモデルを実際に使ったクライアントの User-Agent を ua に渡す。
    """
    body = {"model": model or LONG_PROBE_MODEL, "max_tokens": 1,
            "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
            "messages": [{"role": "user", "content": "OK"}]}
    req = urllib.request.Request(MESSAGES_URL, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {token}", "anthropic-version": "2023-06-01",
        "anthropic-beta": "oauth-2025-04-20", "Content-Type": "application/json", "User-Agent": ua or UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            res.read()
            return res.status, {k.lower(): v for k, v in res.headers.items()}
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}


def usage_from_headers(hdr: dict) -> dict | None:
    """会話の応答ヘッダーを、usage_summary と同じ形の残量に直す。読めなければ None。"""
    wins = Orchestrator._windows(hdr)
    out = {"five_hour": None, "seven_day": None, "scoped": []}
    for name, key in (("5h", "five_hour"), ("7d", "seven_day")):
        d = wins.get(name) or {}
        if "utilization" in d or "reset" in d:
            pct = d.get("utilization")
            out[key] = {"pct": round(pct * 100.0, 2) if pct is not None else None, "resets_at": d.get("reset")}
    if out["five_hour"] is None and out["seven_day"] is None:
        return None
    over = (hdr.get(ORCH_RL_PREFIX + "overage-status") or "").lower()
    out["metered"] = {"enabled": (over != "rejected") if over else None,
                      "reason": hdr.get(ORCH_RL_PREFIX + "overage-disabled-reason")}
    return out


def model_pool_name(model: str | None) -> str:
    """モデル ID から、モデル別の枠の名前を作る（claude-fable-5-2 → "Fable"）。

    usage API はこの名前を返すが、長期トークンでは usage API を読めない。応答ヘッダーの
    枠の名前（7d_oi など）からもモデルは分からないので、リクエストのモデルから作る。
    """
    m = re.match(r"claude-([a-z]+)", (model or "").lower())
    return m.group(1).capitalize() if m else ""


def scoped_from_headers(hdr: dict) -> dict | None:
    """応答ヘッダーにモデル別の枠がちょうど 1 つあれば、その {"pct", "resets_at"}。"""
    extra = [d for n, d in Orchestrator._windows(hdr).items()
             if n not in ("5h", "7d") and ("utilization" in d or "reset" in d)]
    if len(extra) != 1:
        return None
    pct = extra[0].get("utilization")
    return {"pct": round(pct * 100.0, 2) if pct is not None else None, "resets_at": extra[0].get("reset")}


def known_pools() -> dict:
    """サーバーが会話から覚えた、モデル別の枠。{名前: {"model", "ua", "ts"}}。"""
    saved = read_json(ORCH_POOLS_PATH, {})
    return {k: v for k, v in saved.items() if isinstance(v, dict) and v.get("model")} if isinstance(saved, dict) else {}


def probe_long(slug: str, oauth: dict, res: dict) -> dict:
    """長期トークンのアカウントの残量。1 トークン送って応答ヘッダーで読む。

    サーバーがクライアントの代わりに実行しているコマンド（`mag status` など）では、
    サーバー本体が最近読んだ値を使い、表示のたびに送らない。
    """
    if (oauth.get("expiresAt") or 0) / 1000.0 <= now():
        res["error"] = T("long-lived token expired — issue a new one with `claude setup-token`",
                         "長期トークンの期限切れ — `claude setup-token` で発行し直してください")
        res["dead"] = True
        return res
    saved = (read_json(ORCH_USAGE_PATH, {}) or {}).get(slug) if os.environ.get("MAGAZINE_SERVER_EXEC") else None
    if (isinstance(saved, dict) and saved.get("ok")
            and now() - max(saved.get("ts") or 0, saved.get("seen") or 0) < LONG_PROBE_EVERY):
        res.update({"ok": True, "five_hour": saved.get("five_hour"), "seven_day": saved.get("seven_day"),
                    "scoped": saved.get("scoped") or [], "metered": saved.get("metered") or {}})
        return res
    try:
        status, hdr = inference_probe(oauth["accessToken"])
    except (urllib.error.URLError, OSError):
        res.update({"error": T("network unreachable", "ネットワーク到達不可"), "info_unavailable": True, "offline": True})
        return res
    if status == 401:
        res["error"] = T("long-lived token refused (revoked?)", "長期トークンが拒否されました（取り消された可能性）")
        res["dead"] = True
        return res
    u = usage_from_headers(hdr)
    if not u:
        res.update({"error": f"HTTP {status}", "info_unavailable": True})
        return res
    res.update({"ok": True, **u})
    # モデル別の枠は、そのモデルへ送った応答にしか載らない。覚えている枠ごとに 1 トークン送る
    for name, how in known_pools().items():
        try:
            _st, h = inference_probe(oauth["accessToken"], model=how["model"], ua=how.get("ua"))
        except (urllib.error.URLError, OSError):
            continue
        if sc := scoped_from_headers(h):
            res["scoped"].append({"model": name, **sc})
    return res


def long_token_matches(token_usage: dict, known: dict | None) -> tuple[bool | None, str]:
    """トークンの残量と、登録済みアカウントの残量を突き合わせる。(一致?, 説明)。比べられなければ None。

    長期トークンからはメールアドレスを読めない（プロフィール API の権限が無い）。
    代わりに、週次の枠の更新時刻と使用率がアカウントごとに違うことを使って本人か確かめる。
    """
    a, b = (token_usage or {}).get("seven_day") or {}, ((known or {}).get("seven_day") or {})
    ra, rb = a.get("resets_at"), b.get("resets_at")
    if not ra or not rb:
        return None, ""
    if abs(ra - rb) > 3600:
        return False, T(f"weekly reset differs: token {fmt_when(ra)}, account {fmt_when(rb)}",
                        f"週次の更新時刻が違います: トークン {fmt_when(ra)}、アカウント {fmt_when(rb)}")
    pa, pb = a.get("pct"), b.get("pct")
    if pa is not None and pb is not None and abs(pa - pb) > 5:
        return False, T(f"weekly usage differs: token {pa:.0f}%, account {pb:.0f}%",
                        f"週次の使用率が違います: トークン {pa:.0f}%、アカウント {pb:.0f}%")
    return True, ""


def probe(slug: str, quiet: bool = True) -> dict:
    """1 アカウントの残量を取得する（情報取得のみ。ここでは cooldown を張らない）。

    重要: /api/oauth/usage 自体に固有のレート制限があり、推論が普通に通る状態でも
    429 を返してくることがある。これを「アカウントが上限」と解釈すると、使える弾を
    誤って弾き飛ばす。実際に上限かどうかは推論側のシグナル
    （statusLine の rate_limits / 出力の実ヒット検知）で判断する。
    """
    res = {"slug": slug, "ok": False, "five_hour": None, "seven_day": None,
           "scoped": [], "error": None, "info_unavailable": False}
    oauth = stored_oauth(slug)
    # 現用の弾は「現用スロットの実物」で見る。本体がトークンを更新した直後は
    # 保管庫のコピーが古いままになるが、それは弾が死んだという意味ではない。
    if not server_enabled() and (main_slug("claude") if relay_enabled() else get_current("claude")) == slug:
        live = current_oauth()
        if live and live.get("accessToken"):
            oauth = live
    if not oauth:
        res["error"] = T("no stored credential in keychain", "Keychain に認証情報がありません")
        return res
    if is_long_lived(oauth):
        return probe_long(slug, oauth, res)
    try:
        oauth = ensure_fresh(slug, oauth)
        exp = oauth.get("expiresAt")
        if exp and (exp / 1000.0) <= now():
            if is_live_oauth(oauth):
                # 現用の更新は本体の仕事。更新されるまで残量が読めないだけで、
                # 弾が死んだわけではないので使用不可にはしない。
                res["error"] = T("waiting for Claude Code to refresh the live token (usage unknown)",
                                 "本体のトークン更新待ち（残量不明）")
                res["info_unavailable"] = True
                return res
            # 期限切れなのに更新できなかった＝refresh token が失効している
            res["error"] = T("needs re-login (refresh token revoked)", "要再ログイン（refresh token 失効）")
            res["dead"] = True
            return res
        u = fetch_usage(oauth)
        s = usage_summary(u)
        res.update({"ok": True, "five_hour": s["five_hour"], "seven_day": s["seven_day"],
                    "scoped": s.get("scoped", []), "metered": s.get("metered") or {}})
    except Limited:
        # usage エンドポイント側の絞り。アカウントの可否は判定できない＝不明として扱う。
        res["error"] = T("usage API returned 429 (usage unknown; requests may still work)", "使用量APIが429（残量不明・リクエストは通る場合あり）")
        res["info_unavailable"] = True
    except (urllib.error.URLError, OSError) as e:
        # 圏外・スリープ復帰直後など。残量が読めないだけで、アカウントは無事。
        res["error"] = T("network unreachable", "ネットワーク到達不可")
        res["info_unavailable"] = True
        res["offline"] = True
        _ = e
    except Exception as e:
        res["error"] = str(e)[:80]
        res["info_unavailable"] = True
    return res


def is_usable(slug: str, p: dict = None) -> tuple[bool, str]:
    cfg = config()
    left = cooldown_left(slug)
    if left > 0:
        cd = state()["cooldowns"][slug]
        return False, f"cooldown ({cd.get('kind')}) → {fmt_when(cd['until'])}"
    if p is None:
        return True, "unknown"
    if p.get("dead"):
        # トークンが死んでいる弾は装填しても 401 になるだけなので飛ばす
        return False, p.get("error") or T("needs re-login", "要再ログイン")
    if not p["ok"]:
        # 残量が読めないだけでは使用不可にしない。使用量API側の 429 でも推論は通ることがある。
        return True, p.get("error") or T("usage unknown", "残量不明")
    # 閾値超えは「予防的にスキップ」であって上限確定ではないので cooldown は張らない。
    # cooldown は実ヒット（出力の上限メッセージ検知）でのみ張る。
    for kind, th in (("five_hour", cfg["five_hour_threshold"]), ("seven_day", cfg["seven_day_threshold"])):
        th = usage_threshold(slug, th)
        pct = (p[kind] or {}).get("pct")
        if pct is not None and pct >= th:
            return False, T(f"{kind} {pct:.1f}% ≥ threshold {th:.1f}%", f"{kind} {pct:.1f}% ≥ 閾値{th:.1f}%")
    return True, "ok"


@serialized_relay_change
def do_load(slug: str, reason: str = "") -> bool:
    if server_enabled():
        return server_select(slug, reason)
    if not relay_prepare_switch(provider_of(find_account(slug) or {})):
        return False
    if provider_of(find_account(slug) or {}) == "codex":
        with codex_auth_lock():
            ok = _do_load(slug, reason)
        if ok and codex_relay_enabled():
            return True                   # ログインは動かしていないので、共有サーバーへ渡すものはない
        return codex_apply_selection() if ok else False
    if provider_of(find_account(slug) or {}) == "antigravity":
        return _do_load(slug, reason)
    # スロットの差し替えと現在弾の記録を、reconcile の読み取りと排他にする
    with claude_switch_lock():
        return _do_load(slug, reason)


def _do_load(slug: str, reason: str = "") -> bool:
    acct = find_account(slug) or {}
    prov = provider_of(acct) if acct else "claude"
    name = display(acct) if acct else slug

    if prov == "codex":
        auth = codex_stored_auth(slug)
        if not auth:
            print(T(f"✗ {name}: no stored credential in keychain", f"✗ {name}: Keychain に認証情報がありません"), file=sys.stderr)
            return False
        outgoing = codex_sync_live()
        # 装填してから死んでいると分かっても遅い（codex 本体が auth.json を
        # 消してしまい、直前まで使えていたログインごと失う）。先に確かめる。
        # 中継が同じ予備を同時に更新しないよう、ロックの中で読み直して更新する。
        auth, dead, checked = codex_fresh_locked(slug, verify=True)
        if dead:
            print(T(f"✗ {name}: {dead} — run `mag login codex {name}` to sign in again "
                    f"(the active account is left as it is)",
                    f"✗ {name}: {dead} — `mag login codex {name}` で入れ直してください"
                    f"（今使っているアカウントはそのままです）"), file=sys.stderr)
            log(f"load refused: {slug}: {dead}")
            return False
        if not checked:
            # 圏外で生死を確かめられなかった。死んでいた場合、装填した瞬間から
            # 新しく始める codex セッションが全部止まる。codex 自体も圏外では
            # 使えないので、待つ方が安い。
            print(T(f"✗ {name}: could not confirm the credential is still valid (network error) — "
                    f"not switching; try again once online (the active account is left as it is)",
                    f"✗ {name}: 認証情報が生きているか確認できません（ネットワークエラー）— "
                    f"切り替えません。接続を確認して再実行してください（今使っているアカウントはそのままです）"),
                  file=sys.stderr)
            log(f"load deferred: {slug}: could not verify (network)")
            return False
        try:
            if codex_relay_enabled():
                # 中継中はログイン（auth.json＝メイン）を動かさない。使う枠だけを切り替え、
                # 中継が次の接続からこのアカウントの認証で送る。
                if get_current("codex"):
                    codex_usage_snapshot(get_current("codex"))
            else:
                # 認証情報と state の持ち主が一致する場合だけ、切替前の記録を保存する。
                # 手動ログインなどで食い違っている場合は他アカウントへの誤帰属を避ける。
                if outgoing and outgoing == get_current("codex"):
                    codex_usage_snapshot(outgoing)
                codex_install_auth(auth)
        except (RuntimeError, OSError) as e:
            print(T(f"✗ failed to activate {name}: {e}", f"✗ {name} への切り替えに失敗: {e}"), file=sys.stderr)
            log(f"load failed: {slug}: {e}")
            return False
    elif prov == "antigravity":
        cred = agy_stored_auth(slug)
        if not cred:
            print(T(f"✗ {name}: no stored credential in keychain", f"✗ {name}: Keychain に認証情報がありません"), file=sys.stderr)
            return False
        # 今の agy のログインが登録済みアカウントの新しいログインなら、先に保管庫へ退避する
        agy_sync_live()
        try:
            agy_install_auth(cred)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            print(T(f"✗ failed to activate {name}: {e}", f"✗ {name} への切り替えに失敗: {e}"), file=sys.stderr)
            log(f"load failed: {slug}: {e}")
            return False
    else:
        oauth = stored_oauth(slug)
        if not oauth:
            print(T(f"✗ {name}: no stored credential in keychain", f"✗ {name}: Keychain に認証情報がありません"), file=sys.stderr)
            return False
        # codex と同じ理由で、現用スロットの最新トークンを先に退避する。
        sync_live_credentials()
        oauth = ensure_fresh(slug, oauth)
        try:
            if relay_enabled():
                # 中継中は本体のログイン（メイン）を動かさない。使う枠だけを切り替え、
                # 次の会話リクエストから中継がこのアカウントの認証で送る。
                exp = oauth.get("expiresAt")
                if exp and (exp / 1000.0) <= now():
                    raise RuntimeError(T("the stored credential has expired; sign in again",
                                         "保管している認証情報が期限切れです。入れ直してください"))
            else:
                install_oauth(oauth)
        except RuntimeError as e:
            print(T(f"✗ failed to activate {name}: {e}", f"✗ {name} への切り替えに失敗: {e}"), file=sys.stderr)
            log(f"load failed: {slug}: {e}")
            return False

    set_current(prov, slug, manual=(reason == "manual"))
    log(f"load[{prov}]: {slug} ({acct.get('email','?')}) {reason}")
    return True


def next_slug(after: str | None, probe_all: bool = True,
              provider: str = "claude") -> tuple[str | None, list]:
    """順送り（マガジン式）で次に使える弾を返す。巡回は同じ provider 内で閉じる。"""
    clear_expired_cooldowns()
    accs = accounts_of(provider)
    if not accs:
        return None, []
    slugs = [a["slug"] for a in accs]
    start = slugs.index(after) if after in slugs else -1
    order = [slugs[(start + i) % len(slugs)] for i in range(1, len(slugs) + 1)]
    # メインが使えるなら、順番に関係なくメインへ戻す（散らばりを最小にする）
    main = main_slug(provider)
    if main and main != after:
        order.remove(main)
        order.insert(0, main)
    report = []
    for cand in order:
        if cooldown_left(cand) > 0:
            cd = state()["cooldowns"][cand]
            report.append((cand, T(f"spent, metered also capped → {fmt_when(cd['until'])}",
                                   f"枠+従量課金とも上限 → {fmt_when(cd['until'])}")
                                  if cd.get("kind") == "spend"
                                  else f"cooldown → {fmt_when(cd['until'])}"))
            continue
        # Codex には残量 API が無い（Cloudflare で 403）ので実ヒット検知に委ねる
        p = probe(cand) if (probe_all and provider == "claude") else None
        ok, why = is_usable(cand, p)
        report.append((cand, why))
        if ok:
            return cand, report
    return None, report


def main_ready(provider: str = "claude", probe_main: bool = True) -> tuple[str | None, str]:
    """予備を使っている間に、メインへ戻ってよい状態になったか。

    戻すのは「自動で予備に移った」ときだけ。`mag use` で選んだアカウントは
    本人の意思なので、メインが空いてもそのままにする。戻した直後に上限で
    また離れる往復を避けるため、メインの使用率は監視の切替閾値より下を求める。
    """
    main, cur = main_slug(provider), get_current(provider)
    if not main or not cur or cur == main:
        return None, "not applicable"
    if manually_selected(cur, provider):
        return None, "manual selection"
    if cooldown_left(main) > 0:
        return None, "main is limited"
    p = probe(main) if (probe_main and provider == "claude") else None
    if p is not None:
        if not p.get("ok"):
            return None, p.get("error") or "usage unknown"
        _kind, pct = peak_window(p)
        if pct is not None and pct >= config()["hotswap_threshold"]:
            return None, f"main at {pct:.0f}%"
        # モデル別の週次枠（7d/Fable など）は、使い切っても他のモデルは動くので
        # 切替や使用可否の判定には混ぜない。ただ戻すのは義務ではなく、そのモデルを
        # 使っていれば戻した途端に止まる。予備が動いている間は、枠が空くまで待つ。
        for sc in p.get("scoped") or []:
            spct = sc.get("pct")
            if isinstance(spct, (int, float)) and spct >= config()["hotswap_threshold"]:
                return None, f"main {sc.get('model')} at {spct:.0f}%"
    ok, why = is_usable(main, p)
    return (main, "ok") if ok else (None, why)


def has_spare(except_slug: str | None, provider: str = "claude") -> bool:
    """API を叩かずに、同じ provider 内に切り替え先が残っているかだけ見る。"""
    return any(a["slug"] != except_slug and cooldown_left(a["slug"]) == 0
               for a in accounts_of(provider))


def soonest_reset() -> tuple[str | None, float | None]:
    best = (None, None)
    for a in accounts():
        cd = (state().get("cooldowns") or {}).get(a["slug"])
        if not cd:
            continue
        u = float(cd["until"])
        if best[1] is None or u < best[1]:
            best = (a["slug"], u)
    return best


# ── コマンド ────────────────────────────────────────────────────────────
def slugify(email: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (email or "acct").lower()).strip("-")
    return base[:40] or "acct"


def slug_for(prov: str, email: str) -> str:
    return {"codex": "cx-", "antigravity": "agy-"}.get(prov, "") + slugify(email)


def store_credential(prov: str, slug: str, cred: dict) -> None:
    {"codex": codex_store_auth, "antigravity": agy_store_auth}.get(prov, store_oauth)(slug, cred)


def refresh_entry(entry: dict, prov: str, cred: dict, ident: dict) -> None:
    """登録エントリの付随情報（プラン等）を最新のログイン結果で更新する。alias は触らない。"""
    entry["email"] = ident["email"]
    entry.pop("lent", None)        # 借り物だったアカウントも、ログインし直せば自前の認証になる
    entry.pop("lent_at", None)
    if prov == "codex":
        entry.update({"plan": ident.get("plan"), "account_id": ident.get("account_id")})
    elif prov == "antigravity":
        entry.update({"auth_method": ident.get("auth_method")})
    else:
        entry.update({"subscription": cred.get("subscriptionType"), "tier": cred.get("rateLimitTier")})


def register_new(prov: str, slug: str, alias: str, cred: dict, ident: dict, accs: list) -> dict:
    """認証情報を保管庫に入れ、alias 付きで台帳に載せる。呼ぶ前に重複検査を済ませておくこと。"""
    store_credential(prov, slug, cred)
    entry = {"slug": slug, "provider": prov, "label": alias, "email": ident["email"],
             "added_at": datetime.now().isoformat(timespec="seconds")}
    refresh_entry(entry, prov, cred, ident)
    accs.append(entry)
    save_accounts(accs)
    n = len([a for a in accs if provider_of(a) == prov])
    plan = f" / {ident.get('plan')}" if ident.get("plan") else ""
    print(T(f"✓ added: {alias} ({ident['email']}{plan}) — {prov} account #{n}",
            f"✓ 追加: {alias} ({ident['email']}{plan}) — {prov} {n} 個目"))
    return entry


def live_identity(prov: str, strict: bool = False) -> tuple[dict | None, dict | None, str | None]:
    """今 CLI にログイン中のアカウントの (認証情報, 素性, エラー)。

    strict のときは、トークンから本人確認できない限り成功にしない
    （`claude auth status` のキャッシュは差し替え直後に前の人を指すことがある）。
    """
    if prov == "codex":
        auth = codex_live_auth()
        if not auth or not (auth.get("tokens") or {}).get("refresh_token"):
            return None, None, T("Not signed in to codex. Run `codex login` first.",
                                 "codex にログインしていません。先に `codex login` を実行してください。")
        if auth.get("auth_mode") == "apikey" or auth.get("OPENAI_API_KEY"):
            return None, None, T("This is an API-key login. Only ChatGPT subscription auth is supported.",
                                 "APIキー方式のログインです。ChatGPT サブスク認証のみ対象です。")
        return auth, codex_identity(auth), None
    if prov == "antigravity":
        if not use_keychain():
            return None, None, T("Antigravity accounts are only supported on macOS for now.",
                                 "Antigravity のアカウントは今のところ macOS のみ対応です。")
        cred = agy_live_auth()
        if not agy_refresh_token(cred):
            return None, None, T("Not signed in to agy. Start `agy` and sign in first.",
                                 "agy にログインしていません。先に `agy` を起動してログインしてください。")
        ident = agy_identity(cred)
        if ident["email"] == "unknown":
            return None, None, T("could not tell which Google account agy is signed in to",
                                 "agy がどの Google アカウントでログインしているか分かりません")
        return cred, ident, None
    oauth = current_oauth()
    if not oauth:
        return None, None, T("No account is currently signed in. Run `claude auth login` first.",
                             "現在ログイン中のアカウントが見つかりません。まず `claude auth login` を実行してください。")
    email = identify_claude_token(oauth.get("accessToken") or "")
    if not email and strict:
        return None, None, T("could not verify who is signed in (network?)",
                             "ログイン中のアカウントを確認できません（ネットワーク?）")
    email = email or auth_status().get("email") or "unknown"
    return oauth, {"email": email}, None


def already_registered_error(slug: str, accs: list) -> str | None:
    hit = next((a for a in accs if a["slug"] == slug), None)
    if not hit:
        return None
    return T(f"this account is already registered as {describe(hit)} — to re-store its credentials run `mag update {display(hit)}`",
             f"このアカウントは {describe(hit)} として登録済みです — 認証情報を入れ直すなら `mag update {display(hit)}`")


def cmd_add(args) -> int:
    """今ログイン中のアカウントを弾倉に登録する。"""
    prov, alias = getattr(args, "provider", "claude"), args.alias.strip()
    if remote_conf() and prov != "antigravity":
        print(remote_own_login_hint(prov, alias), file=sys.stderr)
        return 1
    cred, ident, err = live_identity(prov)
    if err:
        print(f"✗ {err}", file=sys.stderr)
        return 1
    if remote_conf():
        # Google のログインは複数の PC で同じものを使えるので、そのままサーバーへ登録できる
        return remote_cli(["_register"], stdin=json.dumps(
            {"provider": prov, "alias": alias, "cred": cred, "ident": ident}))
    accs = accounts()
    slug = slug_for(prov, ident["email"])
    if err := already_registered_error(slug, accs) or label_conflict_error(alias, accs):
        print(f"✗ {err}", file=sys.stderr)
        return 1
    register_new(prov, slug, alias, cred, ident, accs)
    set_current(prov, slug)
    return 0


# ── 現用に触れないログイン ──────────────────────────────────────────────
# claude / codex は保存先を環境変数で切り替えられる。使い捨ての保存先で
# ログインだけ走らせ、出来た認証情報を保管庫へ移す。走っている
# セッションが掴んでいる現用の認証には一切書き込まない。
def confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def claude_keychain_services() -> set:
    """Keychain にある Claude Code の認証エントリのサービス名一覧（現用は除く）。"""
    if not use_keychain():
        return set()
    try:
        r = subprocess.run(["security", "dump-keychain"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return set()
    return {m for m in re.findall(r'"svce"<blob>="(' + re.escape(LIVE_SERVICE) + r'-[^"]+)"', r.stdout or "")}


def collect_isolated_claude(home: str, env: dict, services_before: set = frozenset()) -> tuple[dict | None, dict | None, str | None]:
    """使い捨ての設定ディレクトリでのログイン結果を回収し、その保存先は消す。

    まず命名規則どおりのサービス名を読む。外れていたら、ログイン前に無かった
    エントリを「今のログインが作ったもの」とみなして拾う（規則変更への保険）。
    """
    creds = None
    if use_keychain():
        svc = isolated_claude_service(home)
        creds = kc_read(svc, LIVE_ACCOUNT)
        if creds:
            kc_delete(svc, LIVE_ACCOUNT)
        else:
            new = claude_keychain_services() - set(services_before)
            if len(new) == 1:
                svc = new.pop()
                creds = kc_read(svc, LIVE_ACCOUNT)
                kc_delete(svc, LIVE_ACCOUNT)
                log(f"login: Keychain のサービス名が想定と違ったので差分で回収 ({svc})")
    creds = creds or read_json(os.path.join(home, ".credentials.json"), None) or {}
    oauth = creds.get("claudeAiOauth")
    if not oauth or not oauth.get("refreshToken"):
        return None, None, T("no credential was produced (login cancelled, or Claude Code changed where it stores it)",
                             "認証情報が得られませんでした（ログイン中止、または Claude Code の保存先が変わった）")
    email = identify_claude_token(oauth.get("accessToken") or "")
    if not email:
        # このキャッシュは今のログインの結果そのものなので信じてよい
        try:
            r = subprocess.run([find_claude_bin(), "auth", "status", "--json"],
                               env=env, capture_output=True, text=True, timeout=20)
            email = (json.loads(r.stdout) or {}).get("email")
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            email = None
    if not email:
        return None, None, T("could not determine the email of the account you signed in to",
                             "ログインしたアカウントのメールを特定できませんでした")
    return oauth, {"email": email}, None


def collect_isolated_codex(home: str) -> tuple[dict | None, dict | None, str | None]:
    auth = read_json(os.path.join(home, "auth.json"), None)
    if not auth or not (auth.get("tokens") or {}).get("refresh_token"):
        return None, None, T("no credential was produced (login cancelled?)", "認証情報が得られませんでした（ログイン中止?）")
    if auth.get("auth_mode") == "apikey" or auth.get("OPENAI_API_KEY"):
        return None, None, T("This is an API-key login. Only ChatGPT subscription auth is supported.",
                             "APIキー方式のログインです。ChatGPT サブスク認証のみ対象です。")
    return auth, codex_identity(auth), None


def isolated_login(prov: str) -> tuple[dict | None, dict | None, str | None]:
    import tempfile, shutil as _sh
    home = os.path.realpath(tempfile.mkdtemp(prefix=f"mag-login-{prov}-"))
    env = dict(os.environ)
    try:
        if prov == "codex":
            env["CODEX_HOME"] = home
            src_cfg = os.path.join(os.path.dirname(CODEX_AUTH_PATH), "config.toml")
            if os.path.exists(src_cfg):
                try:
                    _sh.copy(src_cfg, os.path.join(home, "config.toml"))
                except OSError:
                    pass
            argv = [find_codex_bin(), "login"]
        elif prov == "antigravity":
            # agy は保存先を変える環境変数を持たない。SSH 接続中と判断するとキーチェーンを
            # 使わず HOME 配下のファイルに保存するので、使い捨て HOME と組み合わせて隔離する。
            if not use_keychain():
                return None, None, T("Antigravity accounts are only supported on macOS for now.",
                                     "Antigravity のアカウントは今のところ macOS のみ対応です。")
            env["HOME"] = home
            env["SSH_CONNECTION"] = "127.0.0.1 0 127.0.0.1 22"
            env["SSH_CLIENT"] = "127.0.0.1 0 22"
            try:
                env["SSH_TTY"] = os.ttyname(sys.stdin.fileno())
            except OSError:
                env["SSH_TTY"] = "/dev/tty"
            argv = [find_agy_bin()]
            print(T("  Sign in from the agy screen, then quit agy (/exit or Ctrl-C) to finish.",
                    "  agy の画面でログインし、終わったら agy を終了してください（/exit か Ctrl-C）。"))
        else:
            env["CLAUDE_CONFIG_DIR"] = home
            argv = [find_claude_bin(), "auth", "login"]
            services_before = claude_keychain_services()
        print(T(f"→ running `{' '.join([os.path.basename(argv[0])] + argv[1:])}` in a throwaway profile; the active account is not touched",
                f"→ 使い捨てのプロファイルで `{os.path.basename(argv[0])} {' '.join(argv[1:])}` を実行します（使用中の認証には触れません）"))
        try:
            r = subprocess.run(argv, env=env, cwd=home if prov == "antigravity" else None)
        except OSError as e:
            return None, None, str(e)
        if prov == "antigravity":
            # agy は Ctrl-C で終えると 0 以外を返すことがある。終了コードではなく結果で判断する
            return collect_isolated_agy(home)
        if r.returncode != 0:
            return None, None, T(f"login exited with {r.returncode}", f"ログインが終了コード {r.returncode} で終わりました")
        return (collect_isolated_codex(home) if prov == "codex"
                else collect_isolated_claude(home, env, services_before))
    finally:
        _sh.rmtree(home, ignore_errors=True)


def cmd_login(args) -> int:
    """使用中の認証に触れずに別アカウントでログインし、alias を付けて登録する。"""
    prov, alias = args.provider, args.alias.strip()
    email = (getattr(args, "email", None) or "").strip() or None
    if email and not getattr(args, "token", False):
        print(T("✗ --email is only for registering a long-lived token (--token)",
                "✗ --email は長期トークン（--token）で登録するときだけ使えます"), file=sys.stderr)
        return 1
    if getattr(args, "token", False):
        return login_long_token(prov, alias, email)
    rem = remote_conf()
    if rem:
        # 登録先はサーバー。ブラウザでのログインだけをこの PC で行い、結果をサーバーへ渡す。
        if remote_cli(["_register"], stdin=json.dumps({"check": True, "provider": prov, "alias": alias})) != 0:
            return 1
    elif rc := login_precheck(prov, alias):
        return rc
    cred, ident, err = isolated_login(prov)
    if err:
        print(f"✗ {err}", file=sys.stderr)
        return 1
    if rem:
        return remote_cli(["_register"], stdin=json.dumps(
            {"provider": prov, "alias": alias, "cred": cred, "ident": ident}))
    return login_register(prov, alias, cred, ident)


def login_long_token(prov: str, alias: str, email: str | None = None) -> int:
    """`claude setup-token` で発行した長期トークンを、登録済みのアカウントに付ける。

    email を渡すと、まだ登録していないアカウントもこのトークンだけで登録する（ブラウザでのログインなし）。
    """
    if prov != "claude":
        print(T("✗ long-lived tokens exist only for Claude", "✗ 長期トークンは Claude だけです"), file=sys.stderr)
        return 1
    if sys.stdin.isatty():
        import getpass
        print(T("Paste the token printed by `claude setup-token` (run it while claude.ai in the browser is signed in as this account).",
                "`claude setup-token` が表示したトークンを貼り付けてください（ブラウザの claude.ai をこのアカウントでログインした状態で発行したもの）。"))
        token = getpass.getpass(T("long-lived token: ", "長期トークン: "))
    else:
        token = sys.stdin.read()
    token = (token or "").strip()
    if not LONG_TOKEN_RE.fullmatch(token):
        print(T("✗ that does not look like a token from `claude setup-token` (sk-ant-oat01-…)",
                "✗ `claude setup-token` のトークン（sk-ant-oat01-…）ではないようです"), file=sys.stderr)
        return 1
    req = {"provider": prov, "alias": alias, "long_lived": True, "cred": long_token_oauth(token)}
    if email:
        req["email"] = email
    if remote_conf():
        return remote_cli(["_register"], stdin=json.dumps(req))
    return long_token_register(alias, req["cred"], email)


def long_token_check(oauth: dict) -> tuple[dict | None, str | None]:
    """長期トークンで 1 トークンの会話を送り、(残量, 失敗の説明) を返す。"""
    try:
        status, hdr = inference_probe(oauth["accessToken"])
    except (urllib.error.URLError, OSError) as e:
        return None, T(f"could not reach Anthropic to check the token: {e}", f"トークンを確かめるために Anthropic へ接続できません: {e}")
    if status == 401:
        return None, T("Anthropic refused the token", "Anthropic がトークンを受け付けませんでした")
    got = usage_from_headers(hdr)
    if not got:
        return None, T(f"the token could not be checked (HTTP {status})", f"トークンを確かめられませんでした（HTTP {status}）")
    return got, None


def long_token_register_new(alias: str, oauth: dict, email: str) -> int:
    """まだ登録していないアカウントを、長期トークンだけで登録する。"""
    if "@" not in email or any(c.isspace() for c in email):
        print(T(f"✗ '{email}' does not look like an email address", f"✗ '{email}' はメールアドレスではないようです"), file=sys.stderr)
        return 1
    accs = accounts()
    if err := label_conflict_error(alias, accs):
        print(f"✗ {err}", file=sys.stderr)
        return 1
    got, err = long_token_check(oauth)
    if err:
        print(f"✗ {err}", file=sys.stderr)
        return 1
    # メールアドレスは確かめられない。せめて、登録済みのアカウントのトークンでないことは確かめる
    usage = (read_json(ORCH_USAGE_PATH, {}) or {}) if server_enabled() else {}
    for a in (a for a in accs if provider_of(a) == "claude"):
        known = usage.get(a["slug"])
        if not (isinstance(known, dict) and known.get("ok")):
            known = probe(a["slug"])
        if long_token_matches(got, known if known.get("ok") else None)[0]:
            print(T(f"✗ this token seems to belong to {describe(a)} (same weekly reset and usage). "
                    f"Check which account claude.ai in the browser is signed in as, and issue it again.",
                    f"✗ このトークンは {describe(a)} のもののようです（週次の更新時刻と使用率が同じ）。"
                    f"ブラウザの claude.ai がどのアカウントでログインしているか確かめて、発行し直してください。"),
                  file=sys.stderr)
            return 1
    register_new("claude", slug_for("claude", email), alias, oauth, {"email": email}, accs)
    log(f"login: {slug_for('claude', email)} を長期トークンで登録しました")
    until = datetime.fromtimestamp(oauth["expiresAt"] / 1000).strftime("%Y-%m-%d")
    print(T(f"  long-lived token, valid until about {until}; no browser sign-in needed until then",
            f"  長期トークンです。{until} ごろまで有効で、それまでブラウザでのログインは不要です"))
    if server_enabled():
        print(T("  the server uses it in turn (soonest weekly reset first)",
                "  サーバーが順番に使います（週次の更新が近いものから）"))
    return 0


def long_token_register(alias: str, oauth: dict, email: str | None = None) -> int:
    """（サーバーまたは単独の PC で）長期トークンを確かめて、そのアカウントの認証として保管する。"""
    if email:
        # 長期トークンからはメールアドレスを読めないので、新しいアカウントは持ち主が名乗る
        known = next((a for a in accounts() if a["slug"] == slug_for("claude", email)), None)
        if not known:
            return long_token_register_new(alias, oauth, email)
        acct = known                     # 登録済みのアカウントなら、そちらに付ける（alias は変えない）
    else:
        acct, err = resolve_account(alias)
        if not acct or provider_of(acct) != "claude":
            print(f"✗ {err or T(f'{alias} is not a Claude account', f'{alias} は Claude のアカウントではありません')}"
                  + T(" — a long-lived token is attached to a registered Claude account (see `mag list`);"
                      " to register a new account with it, add --email",
                      " — 長期トークンは登録済みの Claude アカウントに付けます（名前は `mag list` で確認）。"
                      "新しいアカウントをこのトークンで登録するなら --email を付けてください"), file=sys.stderr)
            return 1
    slug, name = acct["slug"], display(acct)
    got, err = long_token_check(oauth)
    if err:
        print(f"✗ {err}", file=sys.stderr)
        return 1
    old = stored_oauth(slug)
    known = None
    if server_enabled():
        known = (read_json(ORCH_USAGE_PATH, {}) or {}).get(slug)
    if not (isinstance(known, dict) and known.get("ok")) and old and not is_long_lived(old):
        p = probe(slug)
        known = p if p.get("ok") else None
    same, why = long_token_matches(got, known)
    if same is False:
        print(T(f"✗ this token does not seem to belong to {name} ({why}). Check that claude.ai in the browser is signed in as {name} and issue it again.",
                f"✗ このトークンは {name} のものではないようです（{why}）。ブラウザの claude.ai が {name} でログインしているか確かめて、発行し直してください。"),
              file=sys.stderr)
        return 1
    accs = accounts()
    entry = next(a for a in accs if a["slug"] == slug)
    store_oauth(slug, {**oauth, **{k: old[k] for k in ("subscriptionType", "rateLimitTier") if old and old.get(k)}})
    entry.pop("lent", None)
    entry.pop("lent_at", None)
    save_accounts(accs)
    log(f"login: {slug} を長期トークンに切り替えました")
    until = datetime.fromtimestamp(oauth["expiresAt"] / 1000).strftime("%Y-%m-%d")
    print(T(f"✓ {name}: now uses a long-lived token (valid until about {until}; no browser sign-in needed until then)",
            f"✓ {name}: 長期トークンに切り替えました（{until} ごろまで有効。それまでブラウザでのログインは不要です）"))
    if same is None:
        print(T(f"  ⚠ could not confirm the token belongs to {name} (its usage is not known yet). If the usage shown by `mag status` looks wrong, issue the token again.",
                f"  ⚠ {name} 本人のトークンか確かめられませんでした（残量がまだ読めていないため）。`mag status` の残量がおかしければ発行し直してください。"))
    return 0


def sign_in_note(prov: str, slug: str) -> str:
    """`mag list` に添える、ログインの期限。近いものだけ目立たせる。"""
    if prov != "claude":
        return ""
    oauth = stored_oauth(slug) or {}
    if is_long_lived(oauth):
        until, warn_days, kind = (oauth.get("expiresAt") or 0) / 1000.0, 30, T("long-lived token", "長期トークン")
    elif oauth.get("refreshTokenExpiresAt"):
        until, warn_days, kind = oauth["refreshTokenExpiresAt"] / 1000.0, 7, T("sign-in", "ログイン期限")
    else:
        return ""
    days = (until - now()) / 86400.0
    when = datetime.fromtimestamp(until).strftime("%Y-%m-%d" if days > 60 else "%m/%d")
    if days > warn_days:
        return f"  \033[2m{kind} {when}\033[0m"
    hint = (T(" — issue a new one with `claude setup-token`", " — `claude setup-token` で発行し直してください") if is_long_lived(oauth)
            else T(" — switch to a long-lived token: `mag login claude NAME --token`",
                   " — 長期トークンに切り替え: `mag login claude 名前 --token`"))
    return f"  \033[33m⚠ {kind} {when}（{T('in', 'あと')} {max(0, int(days))} {T('days', '日')}）{hint}\033[0m"


def login_precheck(prov: str, alias: str) -> int:
    """ログインを始める前に分かる alias の問題を弾く。"""
    if not alias:
        print(T("✗ alias is empty", "✗ alias が空です"), file=sys.stderr)
        return 1
    if err := alias_reserved_error(alias):
        print(f"✗ {err}", file=sys.stderr)
        return 1
    taken = label_taken_by(alias, accounts())
    # provider が違えば同じメールでも別エントリになるため、ログイン後に
    # 衝突が解消する可能性はない。不要な認証を始める前に弾く。
    if taken and provider_of(taken) != prov:
        err = label_conflict_error(alias, [taken])
        print(f"✗ {err}", file=sys.stderr)
        return 1
    if taken:
        print(T(f"note: alias '{alias}' is {describe(taken)}. Signing in as that account re-stores its credentials; any other account is refused.",
                f"注: alias '{alias}' は {describe(taken)} です。同じアカウントでログインすれば認証の入れ直し、別アカウントなら拒否します。"))
    return 0


def login_register(prov: str, alias: str, cred: dict, ident: dict) -> int:
    """ログインで得た認証情報を、alias を付けて登録する（登録済みなら入れ直す）。"""
    accs = accounts()   # ログインの間に変わっているかもしれないので読み直す
    slug = slug_for(prov, ident["email"])
    hit = next((a for a in accs if a["slug"] == slug), None)
    if not hit:
        if err := label_conflict_error(alias, accs):
            print(f"✗ {err}", file=sys.stderr)
            return 1
        register_new(prov, slug, alias, cred, ident, accs)
        if server_enabled():
            print(T("  the server uses it in turn (soonest weekly reset first)",
                    "  サーバーが順番に使います（週次の更新が近いものから）"))
        else:
            print(T(f"  the active {prov} account is unchanged — switch with `mag use {alias}`",
                    f"  使用中の {prov} アカウントはそのままです — 切り替えるなら `mag use {alias}`"))
        return 0
    # 登録済みのアカウントに再ログインした
    store_credential(prov, slug, cred)
    refresh_entry(hit, prov, cred, ident)
    save_accounts(accs)
    if display(hit).lower() == alias.lower():
        print(T(f"↻ updated credentials: {describe(hit)}", f"↻ 認証情報を入れ直しました: {describe(hit)}"))
        return 0
    other = label_taken_by(alias, accs, except_slug=slug)
    if other:
        print(T(f"↻ updated credentials: {describe(hit)}. alias '{alias}' is already used by {describe(other)}, so the name is unchanged",
                f"↻ 認証情報を入れ直しました: {describe(hit)}。alias '{alias}' は {describe(other)} が使用中なので名前は変えていません"))
        return 0
    if confirm(T(f"this account is already registered as {describe(hit)}. Rename it to '{alias}'?",
                 f"このアカウントは {describe(hit)} として登録済みです。alias を '{alias}' に変えますか?")):
        old = display(hit)
        hit["label"] = alias
        save_accounts(accs)
        print(T(f"✓ renamed: {old} → {alias}, credentials updated", f"✓ 改名: {old} → {alias}、認証情報も入れ直しました"))
    else:
        print(T(f"↻ updated credentials: {describe(hit)} (alias unchanged; `mag rename` to change it later)",
                f"↻ 認証情報を入れ直しました: {describe(hit)}（alias はそのまま。変えるなら `mag rename`）"))
    return 0


def cmd_update(args) -> int:
    """登録済みアカウントの認証情報を、今ログイン中のものに入れ直す。

    別アカウントでログインしたまま呼ぶと、その alias の保管庫を上書きして
    しまうので、本人確認が取れてメールが一致するときだけ通す。
    """
    if remote_conf():
        print(remote_own_login_hint("PROVIDER", args.alias), file=sys.stderr)
        return 1
    acct, err = resolve_account(args.alias)
    if not acct:
        print(f"✗ {err}", file=sys.stderr)
        return 1
    prov, slug = provider_of(acct), acct["slug"]
    cred, ident, err = live_identity(prov, strict=True)
    if err:
        print(T(f"✗ {err} — leaving {display(acct)} untouched", f"✗ {err} — {display(acct)} には触りません"), file=sys.stderr)
        return 1
    if (acct.get("email") or "").lower() != (ident["email"] or "").lower():
        print(T(f"✗ signed in as {ident['email']}, but {display(acct)} is {acct.get('email')} — sign in as that account first",
                f"✗ 今のログインは {ident['email']} ですが、{display(acct)} は {acct.get('email')} です — そのアカウントでログインし直してください"),
              file=sys.stderr)
        return 1
    accs = accounts()
    me = next(a for a in accs if a["slug"] == slug)
    store_credential(prov, slug, cred)
    refresh_entry(me, prov, cred, ident)
    save_accounts(accs)
    set_current(prov, slug)
    print(T(f"↻ updated credentials: {describe(acct)}", f"↻ 認証情報を入れ直しました: {describe(acct)}"))
    return 0


def cmd_remove(args) -> int:
    acct, err = resolve_account(args.name)
    if not acct:
        print(f"✗ {err}", file=sys.stderr)
        return 1
    slug = acct["slug"]
    save_accounts([a for a in accounts() if a["slug"] != slug])
    kc_delete({"codex": CODEX_MAG_SERVICE, "antigravity": AGY_MAG_SERVICE}.get(provider_of(acct), MAG_SERVICE), slug)
    print(T(f"✓ removed: {describe(acct)}", f"✓ 削除: {describe(acct)}"))
    return 0


def cmd_rename(args) -> int:
    """alias を付け替える。slug（内部キー）は動かさないので認証情報はそのまま。"""
    acct, err = resolve_account(args.name)
    if not acct:
        print(f"✗ {err}", file=sys.stderr)
        return 1
    new = args.new_name.strip()
    if not new:
        print(T("✗ new alias is empty", "✗ 新しい alias が空です"), file=sys.stderr)
        return 1
    accs = accounts()
    if err := label_conflict_error(new, accs, acct["slug"]):
        print(f"✗ {err}", file=sys.stderr)
        return 1
    old = display(acct)
    for a in accs:
        if a["slug"] == acct["slug"]:
            a["label"] = new
    save_accounts(accs)
    print(T(f"✓ renamed: {old} → {new} ({acct.get('email', '?')})",
            f"✓ 改名: {old} → {new} ({acct.get('email', '?')})"))
    return 0


def cmd_main(args) -> int:
    """メインアカウントを指定・表示・解除する（provider ごとに 1 つ）。"""
    clear = getattr(args, "clear", None)
    target = getattr(args, "provider", None)
    if (server_enabled() or remote_conf()) and (args.name or "").strip().lower() != "clear" and not clear:
        print(T("With a magazine server there is no main account to choose: each machine's own sign-in keeps"
                " Artifacts and the rest, and the server picks whose usage each request spends.",
                "magazine server を使うときは、メインを選ぶ必要がありません。Artifact などは各 PC のログインに残り、"
                "どのアカウントの枠で送るかはサーバーがリクエストごとに選びます。"),
              file=sys.stderr if args.name else sys.stdout)
        return 1 if args.name else 0
    if (args.name or "").strip().lower() == "clear":
        clear = target or "all"
    elif target:
        print(T("✗ a provider is only taken after `clear`: `mag main clear [claude|codex]`",
                "✗ claude / codex を付けるのは解除のときだけです: `mag main clear [claude|codex]`"), file=sys.stderr)
        return 1
    if clear:
        provs = ("claude", "codex") if clear == "all" else (clear,)
        for prov in provs:
            if prov == "claude" and (relay_enabled() or relay_settings_installed()):
                if relay_turn_off(operation="mag main clear") != 0:
                    return 1
            if prov == "codex" and (codex_relay_enabled() or codex_config_installed()):
                if codex_relay_turn_off(operation="mag main clear") != 0:
                    return 1
            had = main_slug(prov)
            set_main(None, prov)
            if had or clear != "all":
                print(T(f"✓ {prov}: no main account", f"✓ {prov}: メインアカウントを解除しました"))
        return 0
    if not args.name:
        shown = False
        for prov, title in (("claude", "Claude Code"), ("codex", "Codex / ChatGPT")):
            if not accounts_of(prov):
                continue
            shown = True
            main = main_slug(prov)
            print(f"{title}: " + (describe(find_account(main)) if main
                                  else T("(not set — `mag main ALIAS`)", "(未設定 — `mag main ALIAS` で指定)")))
        if not shown:
            print(T("No accounts registered. Add one with `mag add`.",
                    "アカウントが未登録です。`mag add` で登録してください。"))
            return 1
        return 0
    acct, err = resolve_account(args.name)
    if not acct:
        print(f"✗ {err}", file=sys.stderr)
        return 1
    prov = provider_of(acct)
    if prov == "antigravity":
        print(T("✗ a main account is not supported for Antigravity yet (switching replaces the agy sign-in)",
                "✗ Antigravity はメインアカウントにまだ対応していません（切り替えは agy のログインを入れ替えます）"),
              file=sys.stderr)
        return 1
    set_main(acct["slug"], prov)
    print(T(f"★ main {prov} account: {describe(acct)}", f"★ {prov} のメインアカウント: {describe(acct)}"))
    if not IS_WINDOWS:
        # メインを決めたら中継も ON: ログインはメインに固定し、切り替えるのは利用枠だけにする
        app = "Claude Code" if prov == "claude" else "Codex"
        enable = relay_turn_on if prov == "claude" else codex_relay_turn_on
        if enable(operation="mag main") != 0:
            print(T(f"  The main account is set, but switching still replaces the {app} login."
                    f" Fix the problem above and run `mag relay on {prov}`.",
                    f"  メインは設定しましたが、切り替えは従来どおり {app} のログインを入れ替えます。"
                    f"上の問題を直して `mag relay on {prov}` を実行してください。"), file=sys.stderr)
            return 1
        print(T("  When a spare's usage is in use, magazine moves back to this account's usage as soon as it is usable"
                " (`mag watch` checks every few minutes; a `mag use` choice is left alone).",
                "  予備の利用枠を使っていても、メインの枠が使えるようになり次第こちらへ戻します"
                "（`mag watch` が数分おきに確認。`mag use` で選んだアカウントはそのまま）。"))
        return 0
    print(T("  When a spare is in use, magazine switches back here as soon as this account is usable again "
            "(`mag watch` checks every few minutes; a `mag use` choice is left alone).",
            "  予備に移っても、ここが使えるようになり次第こちらへ戻します"
            "（`mag watch` が数分おきに確認。`mag use` で選んだアカウントはそのまま）。"))
    if get_current(prov) != acct["slug"]:
        print(T(f"  Active now: {label_of(get_current(prov))}. Switch now with `mag use {display(acct)}`.",
                f"  いま使用中: {label_of(get_current(prov))}。すぐ切り替えるなら `mag use {display(acct)}`。"))
    return 0


def cmd_relay(args) -> int:
    """利用枠だけを予備へ回す中継の on / off / status / serve。"""
    action = args.action or "status"
    if action == "serve" and getattr(args, "provider", None) is None:
        return relay_serve_forever()
    if action == "serve" and getattr(args, "provider", None) == "codex":
        srv = CodexRelayServer(codex_relay_port())
        srv.start()
        print(T(f"Codex relay listening on {codex_relay_url()} (Ctrl-C to stop)",
                f"Codex の中継: {codex_relay_url()} で待ち受け中（Ctrl-C で停止）"))
        try:
            while srv.alive():
                time.sleep(1)
        except KeyboardInterrupt:
            srv.stop()
        return 0
    if action == "serve":
        if not relay_enabled():
            print(T("relay is off — `mag relay on` first", "中継は無効です。先に `mag relay on`"), file=sys.stderr)
            return 1
        srv = RelayServer(relay_port())
        srv.start()
        print(T(f"relay listening on {relay_url()} (Ctrl-C to stop)", f"中継: {relay_url()} で待ち受け中（Ctrl-C で停止）"))
        try:
            while srv.alive():
                time.sleep(1)
        except KeyboardInterrupt:
            srv.stop()
        return 0

    provs = (args.provider,) if getattr(args, "provider", None) else ("claude", "codex")
    if action in ("on", "off"):
        rc = 0
        if action == "on" and len(provs) > 1:
            # 両方まとめて ON のときは、メインのある方だけ（どちらも無ければ Claude の案内を出す）
            provs = (tuple(p for p in provs if main_slug(p)) or ("claude",)) if not remote_conf() else \
                tuple(p for p in provs if p == "claude" or (codex_live_auth() and not codex_config_conflict()))
        for prov in provs:
            if action == "off" and len(provs) > 1 and prov == "codex" \
                    and not (codex_relay_enabled() or codex_config_installed()):
                continue
            if prov == "claude":
                rc |= relay_turn_on() if action == "on" else relay_turn_off()
            else:
                rc |= codex_relay_turn_on() if action == "on" else codex_relay_turn_off()
        return rc

    # status
    rc = 0
    rem = remote_conf()
    if rem:
        for prov, app, on, listening, wired, url in (
                ("claude", "Claude", relay_enabled(), relay_listening, relay_settings_installed, relay_url()),
                ("codex", "Codex", codex_relay_enabled(), codex_relay_listening, codex_config_installed, codex_relay_url())):
            if prov not in provs:
                continue
            print(T(f"{app} relay: {'on' if on else 'off'}", f"{app} の中継: {'ON' if on else 'OFF'}"))
            if on:
                ok_l, ok_w = listening(), wired()
                rc |= int(not (ok_l and ok_w))
                print(T(f"  login: this machine's own sign-in   usage: chosen by {rem['url']}",
                        f"  ログイン: この PC のログイン   利用枠: {rem['url']} が選びます"))
                print(T(f"  listening: {'yes' if ok_l else 'NO'} ({url})",
                        f"  待ち受け: {'OK' if ok_l else 'なし'} ({url})"))
                print(T(f"  settings: {'ok' if ok_w else 'missing — run `mag relay on`'}",
                        f"  設定: {'OK' if ok_w else 'なし — `mag relay on` を再実行'}"))
        return rc
    if "codex" in provs:
        con = codex_relay_enabled()
        print(T(f"Codex relay: {'on' if con else 'off'}", f"Codex の中継: {'ON' if con else 'OFF'}"))
        if con:
            listening, wired = codex_relay_listening(), codex_config_installed()
            rc |= int(not (main_slug("codex") and listening and wired))
            print(T(f"  login (remote control etc.): {label_of(main_slug('codex'))}   usage: {label_of(get_current('codex'))}",
                    f"  ログイン（リモート操作など）: {label_of(main_slug('codex'))}   利用枠: {label_of(get_current('codex'))}"))
            print(T(f"  listening: {'yes' if listening else 'NO — new Codex conversations cannot connect'}"
                    f" ({codex_relay_url()})",
                    f"  待ち受け: {'OK' if listening else 'なし — 新しい Codex の会話が接続できません'}"
                    f" ({codex_relay_url()})"))
            print(T(f"  Codex settings: {'ok' if wired else 'missing — run `mag relay on codex`'}",
                    f"  Codex の設定: {'OK' if wired else 'なし — `mag relay on codex` を再実行'}"))
    if "claude" not in provs:
        return rc
    on = relay_enabled()
    print(T(f"Claude relay: {'on' if on else 'off'}", f"Claude の中継: {'ON' if on else 'OFF'}"))
    if on:
        listening, wired = relay_listening(), relay_settings_installed()
        rc |= int(not (main_slug("claude") and listening and wired))
        print(T(f"  login (Artifacts etc.): {label_of(main_slug('claude'))}   usage: {label_of(get_current('claude'))}",
                f"  ログイン（Artifact など）: {label_of(main_slug('claude'))}   利用枠: {label_of(get_current('claude'))}"))
        print(T(f"  listening: {'yes' if listening else 'NO — Claude Code cannot connect'} ({relay_url()})",
                f"  待ち受け: {'OK' if listening else 'なし — Claude Code が接続できません'} ({relay_url()})"))
        print(T(f"  Claude Code settings: {'ok' if wired else 'missing — run `mag relay on`'}",
                f"  Claude Code の設定: {'OK' if wired else 'なし — `mag relay on` を再実行'}"))
    elif main_slug("claude"):
        print(T("  Switching replaces the Claude Code login. `mag relay on` keeps it on the main account.",
                "  切り替えのたびに Claude Code のログインを入れ替えます。`mag relay on` でメインに固定できます。"))
    return rc


@serialized_relay_change
def relay_turn_on(*, operation: str = "mag relay on") -> int:
    """中継を ON にする（何度呼んでもよい）。`mag main` からも呼ばれる。"""
    if IS_WINDOWS:
        print(T("✗ the relay is not supported on Windows yet", "✗ 中継は Windows ではまだ使えません"), file=sys.stderr)
        return 1
    main = main_slug("claude")
    rem = remote_conf()
    if rem and not current_oauth():
        print(T("✗ sign in to Claude Code on this machine first: `claude auth login`",
                "✗ 先にこの PC の Claude Code でログインしてください: `claude auth login`"), file=sys.stderr)
        return 1
    if not main and not rem:
        print(T("✗ choose the main account first: `mag main ALIAS`",
                "✗ 先にメインアカウントを決めてください: `mag main ALIAS`"), file=sys.stderr)
        return 1
    if conflict := relay_settings_conflict():
        print(T(f"✗ another HTTPS proxy is already configured ({conflict}); the relay cannot be chained to it",
                f"✗ 別の HTTPS プロキシが設定済みです（{conflict}）。中継はこれと併用できません"), file=sys.stderr)
        return 1
    try:
        if not relay_certs_ready():
            relay_make_certs()
    except (RuntimeError, OSError) as e:
        relay_audit("claude", operation, "certificates", type(e).__name__)
        print(T(f"✗ could not create the relay certificate: {e}", f"✗ 中継用の証明書を作れません: {e}"), file=sys.stderr)
        return 1
    already_configured = relay_enabled() and relay_settings_installed()
    set_relay_enabled(True)        # 先に立てる: ログインを入れ替えても「使う枠」は動かさない
    step = "service_start"
    try:
        err = relay_ensure_running("claude")
        if err:
            raise RuntimeError(err)
        step = "main_login"
        err = None if rem else install_main_login()   # サーバー利用時は、この PC のログインがそのままメイン
        if err:
            raise RuntimeError(err)
        step = "apply_client_settings"
        relay_settings_apply(True)
    except (RuntimeError, OSError) as e:
        relay_audit("claude", operation, step, type(e).__name__)
        if step == "service_start" and already_configured:
            # Running clients still point here. Keep the listener wanted so
            # launchd/systemd and the supervisor can recover it.
            relay_audit("claude", operation, "keep_enabled", "service_start_failed")
            print(T(f"✗ Claude Code relay did not respond: {e}. It remains enabled for automatic recovery.",
                    f"✗ Claude Code の中継が応答しません: {e}。中継は有効のまま自動復旧を待ちます。"),
                  file=sys.stderr)
            return 1
        relay_rollback("claude", operation)
        reconcile_current()
        print(T(f"✗ could not enable Claude Code relay: {e}", f"✗ Claude Code の中継を有効にできません: {e}"),
              file=sys.stderr)
        return 1
    if rem:
        print(T(f"✓ relay on: Claude Code stays signed in on this machine; conversations use the accounts on {rem['url']}",
                f"✓ 中継 ON: Claude Code のログインはこの PC のまま、会話は {rem['url']} のアカウントの枠で送ります"))
        print(T("  If the server cannot be reached, requests go out on this machine's own sign-in.",
                "  サーバーに届かないときは、この PC のログインの枠でそのまま送ります。"))
        print(T("  Restart Claude Code sessions that were already open.",
                "  開いていた Claude Code のセッションは再起動してください。"))
        return 0
    print(T(f"✓ relay on: Claude Code stays signed in to {describe(find_account(main))};"
            f" usage is charged to {label_of(get_current('claude'))}",
            f"✓ 中継 ON: Claude Code のログインは {describe(find_account(main))} のまま、"
            f"利用枠は {label_of(get_current('claude'))} から使います"))
    print(T("  Artifacts, Remote Control and everything else stay on the main account.",
            "  Artifact・Remote Control などはすべてメインに残ります。"))
    print(T("  Relay is running (restarts automatically).", "  中継は稼働中です（停止時は自動再起動）。"))
    print(T("  Restart Claude Code sessions that were already open; they keep using the main account's usage.",
            "  開いていた Claude Code のセッションは再起動してください（再起動まではメインの枠を使います）。"))
    return 0


@serialized_relay_change
def relay_turn_off(*, operation: str = "mag relay off") -> int:
    """中継を OFF にし、Claude Code の設定を元に戻す。"""
    enabled = relay_enabled()
    if not enabled and not relay_settings_installed():
        print(T("relay is already off", "中継はすでに OFF です"))
        return 0
    # サーバー利用時は、この PC の保管庫を使っていない。ログインを入れ替えずに設定だけ戻す。
    selected = get_current("claude") if enabled and not remote_conf() else None
    manual = selected and manually_selected(selected)
    try:
        relay_settings_apply(False)
    except (RuntimeError, OSError) as e:
        relay_audit("claude", operation, "restore_client_settings", type(e).__name__)
        print(T(f"✗ could not update Claude Code settings: {e}", f"✗ Claude Code の設定を更新できません: {e}"),
              file=sys.stderr)
        return 1
    set_relay_enabled(False)
    relay_audit("claude", operation, "disable", "ok")
    relay_stop_if_unused("claude", operation)
    selection_restored = True
    if selected and selected != main_slug("claude"):
        try:
            selection_restored = do_load(selected, "manual" if manual else "relay off")
        except (Limited, OSError, RuntimeError):
            selection_restored = False
    if not selection_restored or not selected or selected == main_slug("claude"):
        reconcile_current()
    print(T("✓ relay off. Restart open Claude Code sessions so they stop using the relay.",
            "✓ 中継 OFF。開いている Claude Code のセッションは再起動してください。"))
    print(T("  Switching goes back to replacing the Claude Code login. `mag relay on` turns it back on.",
            "  以後の切り替えは、これまで通り Claude Code のログインを入れ替えます。戻すときは `mag relay on`。"))
    if not selection_restored:
        print(T(f"✗ Relay is off, but Claude Code could not switch to {label_of(selected)}.",
                f"✗ 中継を解除しましたが、Claude Code を {label_of(selected)} に切り替えられませんでした。"),
              file=sys.stderr)
        return 1
    return 0


def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text or "")


def pad_display(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def bar(pct) -> str:
    if pct is None:
        return "－－－－－－－－－－   ?"
    n = int(round(min(100.0, max(0.0, pct)) / 10))
    return "█" * n + "░" * (10 - n) + f" {pct:5.1f}%"


def cmd_status(args) -> int:
    clear_expired_cooldowns()
    # agy の使用量取得は数秒かかり、現在弾の照合を待つ必要もないので先に始める
    pre = None if args.quick else UsagePrefetch().start_agy()
    for prov, slug in (reconcile_current() or {}).items():
        print(T(f"(corrected the active {prov} account to {label_of(slug)} to match reality)",
                f"（{prov} の現在弾を実態に合わせて {label_of(slug)} に修正しました）"))
    if not accounts():
        print(T("No accounts registered. Add one with `mag add`.",
              "アカウントが未登録です。`mag add` で登録してください。"))
        return 1
    if pre is not None:
        # 照合が済んでから（どれが使用中か確定してから）Claude / Codex も同時に取りに行く
        pre.start(providers=("claude", "codex")).wait()
    rc = 0
    for prov, title in (("claude", "Claude Code"), ("codex", "Codex / ChatGPT"), ("antigravity", "Antigravity")):
        accs = accounts_of(prov)
        if not accs:
            continue
        cur = get_current(prov)
        print(T(f"━━ {title} ━━  {len(accs)} account(s)   active: {label_of(cur) if cur else '(none)'}",
                f"━━ {title} ━━  {len(accs)} 個   使用中: {label_of(cur) if cur else '(なし)'}"))
        if server_enabled():
            print("   " + server_banner(prov))
        elif prov == "claude" and relay_enabled():
            ok = relay_listening()
            print(T(f"   relay on: signed in as {label_of(main_slug('claude'))} (Artifacts etc.),"
                    f" usage from ▶{'' if ok else '   ⚠ relay not listening'}",
                    f"   中継 ON: ログインは {label_of(main_slug('claude'))}（Artifact など）、利用枠は ▶"
                    f"{'' if ok else '   ⚠ 中継が待ち受けていません'}"))
        if prov == "codex" and codex_relay_enabled() and not server_enabled():
            ok = codex_relay_listening()
            print(T(f"   relay on: signed in as {label_of(main_slug('codex'))} (remote control etc.),"
                    f" usage from ▶{'' if ok else '   ⚠ relay not listening'}",
                    f"   中継 ON: ログインは {label_of(main_slug('codex'))}（リモート操作など）、利用枠は ▶"
                    f"{'' if ok else '   ⚠ 中継が待ち受けていません'}"))
        rc |= _print_magazine(accs, prov, args, pre)
        if prov == "codex":
            print_codex_sync_status()
        print()
    return rc


def _print_magazine(accs: list, prov: str, args, pre: "UsagePrefetch | None" = None) -> int:
    cur = get_current(prov)
    if pre is None and not args.quick:
        pre = UsagePrefetch().start(providers=(prov,)).wait()
    for a in accs:
        slug = a["slug"]
        mark = "▶" if slug == cur else " "
        line = (f"{mark} {display(a)}{main_mark(slug)}{paying_tags(prov, slug)}  \033[2m{a.get('email') or ''}\033[0m"
                + sign_in_note(prov, slug))
        if args.quick or prov in ("codex", "antigravity"):
            left = cooldown_left(slug)
            extra = a.get("plan")
            suffix = (f"   ⏳ {fmt_when(state()['cooldowns'][slug]['until'])}" if left
                      else "   ready")
            print(line + (f"  ({extra})" if extra else "") + suffix)
            if prov == "codex" and not args.quick:
                auth = codex_stored_auth(slug)
                if not auth:
                    print(T("    ✗ no stored credential in keychain", "    ✗ Keychain に認証情報がありません"))
                usage = pre.codex(slug)
                if usage["note"]:
                    print(f"    {usage['note']}")
                for w in usage["windows"]:
                    print(f"    {w['label']:<10}{bar(w['pct'])}   reset {fmt_usage_reset(w, usage)}")
                if usage.get("reached"):
                    print(T(f"    ⛔ limit reached: {usage['reached']}", f"    ⛔ 上限到達: {usage['reached']}"))
                print_usage_timestamp(usage, indent="    ")
            if prov == "antigravity" and not args.quick:
                if not agy_stored_auth(slug):
                    print(T("    ✗ no stored credential in keychain", "    ✗ Keychain に認証情報がありません"))
                usage = pre.agy(slug)
                if usage["note"]:
                    print(f"    {usage['note']}")
                width = max([display_width(w["label"]) for w in usage["windows"]] + [10]) + 2
                for w in usage["windows"]:
                    print(f"    {pad_display(w['label'], width)}{bar(w['pct'])}   reset {fmt_usage_reset(w, usage)}")
                print_usage_timestamp(usage, indent="    ")
            continue
        p = pre.claude(slug)
        print(line)
        if not p["ok"]:
            print(f"    ? {p['error']}")
        else:
            # 報告された枠だけ並べる。Claude のサブスクは 5 時間枠を返さなくなった
            # （five_hour が null）ので、無い枠を「?」で並べると誤解を招く。
            rows = [(k, p[key] or {}) for k, key in (("5h", "five_hour"), ("7d", "seven_day"))
                    if (p[key] or {}).get("pct") is not None] or [("7d", {})]
            # モデル別の週次枠（Fable など）。全体枠とは別勘定なので同じゲージで並べる。
            rows += [(f"7d/{sc['model']}", sc) for sc in p.get("scoped") or []]
            width = max(4, max(len(k) for k, _ in rows) + 2)
            for key, blk in rows:
                dim = "\033[2m" if "/" in key else ""
                note = ""
                if "/" in key and (blk.get("pct") or 0) >= 80:
                    note = T("  (this model only; others still work)", "  （このモデルのみ・他は使えます）")
                print(f"    {dim}{key:<{width}}\033[0m{bar(blk.get('pct'))}   reset {fmt_when(blk.get('resets_at'))}{note}")
        left = cooldown_left(slug)
        if left > 0:
            cd = state()["cooldowns"][slug]
            if cd.get("kind") == "spend":
                print(T(f"    ⛔ plan window spent, metered credits also capped → {fmt_when(cd['until'])}",
                        f"    ⛔ 枠を使い切り従量課金も上限 → {fmt_when(cd['until'])}"))
            else:
                print(T(f"    ⏳ limited ({cd.get('kind')}) → {fmt_when(cd['until'])}",
                        f"    ⏳ 上限到達 ({cd.get('kind')}) → {fmt_when(cd['until'])}"))
        w = (state().get("warm") or {}).get(slug)
        if w and w.get("for_since") == state().get("last_switch", 0):
            print(T(f"    🔥 pre-check as next account: {'OK (a small request went through)' if w.get('ok') else 'FAILED: ' + w.get('msg','')[:40]}",
                  f"    🔥 切替候補としての事前確認: {'OK（軽いリクエストが通った）' if w.get('ok') else 'NG: ' + w.get('msg','')[:40]}"))
        print()
    return 0


def record_limits(slug: str, data: dict) -> None:
    """観測できた残量を state に控える。

    Codex は「今装填している弾」の分しか記録が残らないので、切り替える前に
    控えておかないと他の弾の残量を二度と表示できなくなる。
    """
    with edit_state() as s:
        s.setdefault("limits", {})[slug] = {**data, "ts": data.get("ts") or now()}


def known_limits(slug: str) -> dict | None:
    return (state().get("limits") or {}).get(slug)


def codex_usage_snapshot(slug: str, refresh: bool = False) -> dict:
    """Display-only snapshot; refresh active accounts when their observation is old."""
    row = {"windows": [], "note": None}
    old = known_limits(slug)
    lim = None
    is_current = get_current("codex") == slug
    if is_current and not refresh:
        since = (state().get("last_switch_by") or {}).get("codex")
        lim = codex_live_limits(only_after=since, exclude_resets=codex_foreign_resets(slug))
    candidates = [v for v in (old, lim) if v and v.get("windows")]
    latest = max(candidates, key=lambda v: v.get("ts") or 0) if candidates else None
    fresh = bool(latest and now() - (latest.get("ts") or 0) < 60
                 and not any(w.get("resets_at") and w["resets_at"] <= now()
                             for w in latest["windows"]))
    attempted = refresh or (is_current and not fresh)
    if attempted:
        lim = codex_probe(slug)
        if lim and lim.get("dead"):
            row["note"] = T("needs re-login (refresh token revoked)", "要再ログイン（refresh token 失効）")
        elif not lim or not lim.get("windows"):
            row["note"] = (lim or {}).get("error") or T("could not read usage", "残量を取得できませんでした")
    elif is_current and fresh:
        lim = latest

    if lim and lim.get("windows") and latest and (latest.get("ts") or 0) > (lim.get("ts") or 0):
        lim = latest
    if lim and not lim.get("dead") and lim.get("windows"):
        row["windows"] = [{"label": w["label"], "pct": w["pct"],
                           "resets_at": w.get("resets_at")} for w in lim["windows"]]
        row["reached"] = lim.get("reached")
        row["observed_ts"] = lim.get("ts") or now()
        record_limits(slug, {"windows": row["windows"], "ts": row["observed_ts"]})
    elif latest:
        row["windows"] = latest["windows"]
        row["stale_ts"] = latest.get("ts")
        if latest is not old:
            record_limits(slug, latest)
    elif not row["note"]:
        row["note"] = T("never observed (use mag limits --refresh to measure)",
                        "未観測（mag limits --refresh で実測できます）")
    return row


def fmt_usage_reset(window: dict, row: dict) -> str:
    reset = window.get("resets_at")
    if row.get("stale_ts") and reset and reset <= now():
        return T("time passed; unverified", "予定時刻経過・未確認")
    return fmt_when(reset)


def print_usage_timestamp(row: dict, indent: str = "      ") -> None:
    ts = row.get("stale_ts") or row.get("observed_ts")
    if not ts:
        return
    at = f"{datetime.fromtimestamp(ts):%m/%d %H:%M}"
    if row.get("stale_ts"):
        text = T(f"(last seen {at}; current usage unknown)", f"(前回観測: {at} 時点・現在の使用量は不明)")
    else:
        text = T(f"(recorded at {at})", f"({at} 時点の記録)")
    print(f"{indent}\033[2m{text}\033[0m")


def is_five_hour_window(w: dict) -> bool:
    """記録済みの枠が Claude の 5 時間枠か（旧記録は kind を持たないので表示名で見る）。"""
    return w.get("kind") == "five_hour" or w.get("label") in ("5-hour", "5時間")


USAGE_FETCH_DEADLINE = AGY_USAGE_TIMEOUT + 15.0   # 一番遅い agy でも間に合う長さ


class UsagePrefetch:
    """全アカウントの残量を、provider をまたいで同時に取りに行く。

    1 件ずつ順に取ると、アカウントが増えるほど表示が遅くなる（Claude は 1 件
    0.3 秒前後、agy は起動に数秒）。全部を別々のスレッドで同時に始め、表示する
    ときに結果を待つ。agy はほかの処理（現在弾の照合など）に依存しないので、
    `start_agy()` で一番先に始めておける。
    """

    def __init__(self, refresh: bool = False):
        self.refresh = refresh
        self.results = {}
        self.threads = []
        self.agy_started = False

    def _spawn(self, key, fn) -> None:
        def run():
            try:
                self.results[key] = fn()
            except Exception as e:      # 1 件の失敗で一覧全体を止めない
                self.results[key] = {"_error": str(e)[:80]}
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append(t)

    def start_agy(self) -> "UsagePrefetch":
        if self.agy_started or not accounts_of("antigravity"):
            return self
        self.agy_started = True

        def agy_all():
            live = agy_sync_live()
            # 実測するのはログイン中の 1 件だけ（他は記録を読むだけなので一瞬）
            return {"live": live, "rows": {a["slug"]: agy_usage_snapshot(a["slug"], refresh=self.refresh, live_slug=live)
                                           for a in accounts_of("antigravity")}}
        self._spawn("antigravity", agy_all)
        return self

    def start(self, providers=("claude", "codex", "antigravity")) -> "UsagePrefetch":
        if "antigravity" in providers:
            self.start_agy()
        if "claude" in providers:
            for a in accounts_of("claude"):
                self._spawn(("claude", a["slug"]), lambda s=a["slug"]: probe(s))
        if "codex" in providers:
            for a in accounts_of("codex"):
                self._spawn(("codex", a["slug"]),
                            lambda s=a["slug"]: codex_usage_snapshot(s, refresh=self.refresh))
        return self

    def wait(self) -> "UsagePrefetch":
        deadline = now() + USAGE_FETCH_DEADLINE
        for t in self.threads:
            t.join(timeout=max(0.0, deadline - now()))
        return self

    def claude(self, slug: str) -> dict:
        p = self.results.get(("claude", slug))
        if not p or "_error" in p:
            err = (p or {}).get("_error") or T("usage lookup timed out", "残量の取得が時間切れ")
            return {"slug": slug, "ok": False, "five_hour": None, "seven_day": None, "scoped": [],
                    "error": err, "info_unavailable": True}
        return p

    def codex(self, slug: str) -> dict:
        row = self.results.get(("codex", slug))
        if not row or "_error" in row:
            return {"windows": [], "note": (row or {}).get("_error")
                    or T("usage lookup timed out", "残量の取得が時間切れ")}
        return row

    def agy_live(self) -> str | None:
        return (self.results.get("antigravity") or {}).get("live")

    def agy(self, slug: str) -> dict:
        got = self.results.get("antigravity") or {}
        row = (got.get("rows") or {}).get(slug)
        if not row:
            return {"windows": [], "note": got.get("_error") or T("usage lookup timed out", "残量の取得が時間切れ")}
        return row


def collect_limits(parallel_fetch: bool = True, args_ns=None) -> list:
    """全アカウントの残量を集めて、表示用の行に整える。"""
    rows = []
    claude_accs = accounts_of("claude")
    pre = UsagePrefetch(refresh=getattr(args_ns, "refresh", False))
    if parallel_fetch:
        pre.start().wait()
    else:
        pre.results = {("claude", a["slug"]): probe(a["slug"]) for a in claude_accs}
        pre.results.update({("codex", a["slug"]): codex_usage_snapshot(a["slug"], refresh=pre.refresh)
                            for a in accounts_of("codex")})
        if accounts_of("antigravity"):
            live = agy_sync_live()
            pre.results["antigravity"] = {"live": live, "rows": {
                a["slug"]: agy_usage_snapshot(a["slug"], refresh=pre.refresh, live_slug=live)
                for a in accounts_of("antigravity")}}

    for a in claude_accs:
        slug = a["slug"]
        p = pre.claude(slug)
        row = {"provider": "claude", "slug": slug, "label": a.get("label", slug),
               "current": get_current("claude") == slug, "main": bool(a.get("main")),
               "windows": [], "note": None,
               "cooldown": cooldown_left(slug)}
        if p.get("ok"):
            for key, label in (("five_hour", T("5-hour", "5時間")), ("seven_day", T("weekly", "週次"))):
                blk = p.get(key) or {}
                if blk.get("pct") is not None:
                    row["windows"].append({"label": label, "pct": blk["pct"], "kind": key,
                                           "resets_at": blk.get("resets_at")})
            for sc in p.get("scoped") or []:
                row["windows"].append({"label": T(f"weekly/{sc['model']}", f"週次/{sc['model']}"), "pct": sc["pct"],
                                       "resets_at": sc.get("resets_at"), "scoped": True})
            row["metered"] = p.get("metered") or {}
            record_limits(slug, {"windows": row["windows"]})
        else:
            row["note"] = p.get("error") or T("unavailable", "取得不可")
            old = known_limits(slug)
            if old:
                # 5 時間枠が廃止される前の記録は、もう存在しない枠の数字なので出さない
                row["windows"] = [w for w in old.get("windows") or [] if not is_five_hour_window(w)]
                row["stale_ts"] = old.get("ts")
        rows.append(row)

    for a in accounts_of("codex"):
        slug = a["slug"]
        is_cur = get_current("codex") == slug
        row = {"provider": "codex", "slug": slug, "label": a.get("label", slug),
               "current": is_cur, "main": bool(a.get("main")), "windows": [], "note": None,
               "cooldown": cooldown_left(slug)}
        row.update(pre.codex(slug))
        rows.append(row)

    agy_live = pre.agy_live()
    for a in accounts_of("antigravity"):
        slug = a["slug"]
        row = {"provider": "antigravity", "slug": slug, "label": a.get("label", slug),
               "current": agy_live == slug if agy_live else get_current("antigravity") == slug,
               "main": False, "windows": [], "note": None, "cooldown": cooldown_left(slug)}
        row.update(pre.agy(slug))
        rows.append(row)
    return rows


def cmd_limits(args) -> int:
    """全マガジンの残量を一気に表示する。"""
    rows = collect_limits(args_ns=args)
    if not rows:
        print(T("No accounts registered. Add one with `mag add`.",
              "アカウントが未登録です。`mag add` で登録してください。"))
        return 1
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=float))
        return 0

    titles = {"claude": "🔵 Claude Code", "codex": "🟢 Codex / ChatGPT", "antigravity": "🟣 Antigravity"}
    worst_overall = 0.0
    for prov in ("claude", "codex", "antigravity"):
        group = [r for r in rows if r["provider"] == prov]
        if not group:
            continue
        width = max([display_width(w["label"]) for r in group for w in r["windows"]] + [12])
        print(f"\n\033[1m{titles[prov]}\033[0m")
        if server_enabled():
            print(f"   \033[2m{server_banner(prov)}\033[0m")
        for r in group:
            mark = "\033[32m▶\033[0m" if r["current"] else " "
            name = f"{r['label']}" + (main_mark(r["slug"]) if r.get("main") else "") + paying_tags(prov, r["slug"])
            head = f" {mark} {name}"
            if r["cooldown"] > 0:
                cd = state()["cooldowns"][r["slug"]]
                if cd.get("kind") == "spend":
                    head += T(f"  \033[31m⛔ plan window spent, metered credits also capped → {fmt_when(cd['until'])}\033[0m",
                              f"  \033[31m⛔ 枠を使い切り従量課金も上限 → {fmt_when(cd['until'])}\033[0m")
                else:
                    head += T(f"  \033[31m⏳ limited → {fmt_when(cd['until'])}\033[0m",
                              f"  \033[31m⏳ 上限到達 → {fmt_when(cd['until'])}\033[0m")
            print(head)
            if r.get("note"):
                print(f"      \033[2m{r['note']}\033[0m")
            for w in r["windows"]:
                if r["current"]:
                    worst_overall = max(worst_overall, w["pct"] or 0)
                dim = "\033[2m" if w.get("scoped") else ""
                print(f"      {dim}{pad_display(w['label'], width)}\033[0m {bar(w['pct'])}"
                      f"   reset {fmt_usage_reset(w, r)}")
            mt = r.get("metered") or {}
            if mt.get("limit_reached"):
                print(T("      \033[31m⛔ metered credits exhausted (org-capped) — this account just stops\033[0m",
                        "      \033[31m⛔ 従量課金枠も使い切り（組織で停止中）— このアカウントは止まります\033[0m"))
            elif mt.get("enabled"):
                print(T("      \033[33m💸 metered billing ON — going over the plan window will cost money\033[0m",
                        "      \033[33m💸 従量課金が有効 — 枠を超えると課金されます\033[0m"))
            print_usage_timestamp(r)
            if r.get("reached"):
                print(T(f"      \033[31m⛔ limit reached: {r['reached']}\033[0m",
                        f"      \033[31m⛔ 上限到達: {r['reached']}\033[0m"))
    print()
    return 0


def resolve_account(needle: str) -> tuple[dict | None, str]:
    """alias（label）でアカウントを引く。

    優先順: alias 完全一致 → slug 完全一致（内部キー、通常は打たない）
            → alias の前方一致が1件 → alias/メールの部分一致が1件。
    `main` と `codex-main` が両方あっても `main` は前方一致で `main` に決まる。
    """
    accs = accounts()
    n = (needle or "").strip().lower()
    if not n:
        return None, T("account name is empty", "アカウント名が空です")

    def lab(a):
        return (a.get("label") or "").strip().lower()

    exact = [a for a in accs if lab(a) == n]
    if len(exact) == 1:
        return exact[0], ""
    if len(exact) > 1:
        # 旧データで alias が重複している。slug でしか区別できないので、ここだけ出す。
        names = ", ".join(f"{display(a)} [{a['slug']}]" for a in exact)
        return None, T(f"alias '{needle}' is duplicated: {names} — fix with `mag rename <slug> NEW`",
                       f"alias '{needle}' が重複しています: {names} — `mag rename <slug> 新名` で直してください")
    by_slug = next((a for a in accs if a["slug"] == needle), None)
    if by_slug:
        return by_slug, ""
    prefix = [a for a in accs if lab(a).startswith(n)]
    if len(prefix) == 1:
        return prefix[0], ""
    hits = prefix or [a for a in accs
                      if n in lab(a) or n in (a.get("email") or "").lower()]
    if len(hits) == 1:
        return hits[0], ""
    if not hits:
        return None, T(f"no account matches '{needle}'", f"'{needle}' に一致するアカウントがありません")
    names = ", ".join(describe(a) for a in hits)
    return None, T(f"'{needle}' matches several: {names}", f"'{needle}' が複数に一致します: {names}")


@serialized_relay_change
def cmd_load(args) -> int:
    acct, _ = resolve_account(args.alias or "")
    lock = codex_auth_lock() if acct and provider_of(acct) == "codex" else contextlib.nullcontext()
    with lock:
        return _cmd_load(args)


def _cmd_load(args) -> int:
    if getattr(args, "auto", False):
        with edit_state() as s:
            had = dict(s.get("manual_selection") or {})
            s["manual_selection"] = {}
        print(T("✓ back to automatic selection" + (f" (was: {', '.join(label_of(v) for v in had.values())})" if had else ""),
                "✓ 自動選択に戻しました" + (f"（解除: {', '.join(label_of(v) for v in had.values())}）" if had else "")))
        return 0
    acct, err = resolve_account(args.alias or "")
    if not acct:
        print(f"✗ {err}", file=sys.stderr)
        return 1
    prov = provider_of(acct)
    if server_enabled():
        if not do_load(acct["slug"], "manual"):
            return 1
        print(T(f"📌 pinned: {describe(acct)}", f"📌 固定: {describe(acct)}"))
        print(T("  Used first until it runs out; `mag use --auto` returns to the automatic order.",
                "  使い切るまで優先して使います。自動の順番に戻すなら `mag use --auto`。"))
        return 0
    if not relay_prepare_switch(prov, operation="mag use"):
        return 1
    restart_codex = getattr(args, "restart_codex", False)
    if restart_codex and prov != "codex":
        print(T("✗ --restart-codex requires a Codex account.",
                "✗ --restart-codex は Codex アカウントにのみ指定できます。"), file=sys.stderr)
        return 1
    already_active = get_current(prov) == acct["slug"]
    if prov == "claude" and already_active and not relay_enabled():
        live = current_oauth() or {}
        stored = stored_oauth(acct["slug"]) or {}
        already_active = bool(live.get("refreshToken") and
                              live.get("refreshToken") == stored.get("refreshToken"))
    if prov == "codex" and already_active:
        # State can lag a manual login. Confirm the disk account before
        # treating a selection as already active.
        live = codex_live_auth() or {}
        stored = codex_stored_auth(acct["slug"]) or {}
        live_id = (live.get("tokens") or {}).get("account_id")
        stored_id = (stored.get("tokens") or {}).get("account_id")
        live_at = parse_iso(live.get("last_refresh")) or 0
        stored_at = parse_iso(stored.get("last_refresh")) or 0
        # A fresh `mag login` can renew this same account in the vault while
        # the file still contains the revoked login. Install that newer login.
        already_active = bool(live_id and stored_id and live_id == stored_id and live_at >= stored_at)
    if prov == "antigravity" and already_active:
        already_active = agy_sync_live() == acct["slug"]
    if already_active:
        set_current(prov, acct["slug"], manual=True)
        print(T(f"= already active: {describe(acct)}", f"= すでに使用中: {describe(acct)}"))
        print(T("  Manual selection: automatic switching waits for 100% usage.",
                "  手動選択を優先: 使用率100%になるまで自動切替しません。"))
        if prov == "codex":
            return 0 if (codex_relay_enabled() or codex_apply_selection()) else 1
        print_codex_switch_note(prov, display(acct))
        return 0
    if not do_load(acct["slug"], "manual"):
        return 1
    print(T(f"🔁 switched to: {describe(acct)}", f"🔁 切り替え: {describe(acct)}"))
    print(T("  Manual selection: automatic switching waits for 100% usage.",
            "  手動選択を優先: 使用率100%になるまで自動切替しません。"))
    print_codex_switch_note(prov, display(acct))
    return 0


def cmd_next(args) -> int:
    prov = getattr(args, "provider", "claude")
    cur = get_current(prov)
    if server_enabled():
        # サーバーは週次の更新が近い順に使う。次の候補を固定して先に進める。
        order = Orchestrator().candidates(prov)
        if not order:
            print(T(f"✗ No usable {prov} account left.", f"✗ 使える {prov} アカウントがありません。"), file=sys.stderr)
            return 2
        slug = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
        if slug == cur:
            print(T(f"= keeping: {label_of(slug)}", f"= そのまま使用: {label_of(slug)}"))
            return 0
        if not do_load(slug, "manual"):
            return 1
        print(T(f"📌 pinned: {describe(find_account(slug))} — `mag use --auto` returns to the automatic order",
                f"📌 固定: {describe(find_account(slug))} — 自動の順番に戻すなら `mag use --auto`"))
        return 0
    slug, report = next_slug(cur, probe_all=not args.no_probe, provider=prov)
    if not slug:
        print(T(f"✗ No usable {prov} account left.", f"✗ 使える {prov} アカウントがありません。"), file=sys.stderr)
        for s_, why in report:
            print(f"   - {label_of(s_)}: {why}", file=sys.stderr)
        bslug, when = soonest_reset()
        if bslug:
            print(T(f"   earliest recovery: {label_of(bslug)} → {fmt_when(when)}",
                  f"   最短の復帰: {label_of(bslug)} → {fmt_when(when)}"), file=sys.stderr)
        return 2
    if slug == cur:
        print(T(f"= keeping: {label_of(slug)}", f"= そのまま使用: {label_of(slug)}"))
        return 0
    ok = do_load(slug, "next")
    if ok:
        acct = find_account(slug)
        print(T(f"🔁 switched to: {describe(acct)}", f"🔁 切り替え: {describe(acct)}"))
        print_codex_switch_note(prov, display(acct))
    return 0 if ok else 1


def cmd_auto(args) -> int:
    """起動前に、必要なときだけアカウントを切り替える。

    シェルのラッパーから毎回呼ばれるので、既定ではネットワークを叩かない
    （--no-probe）。残量の追跡は常駐監視に任せ、ここはローカルの状態だけを見る。
    起動を遅らせないことと、CLI 本体に干渉しないことを優先する。
    """
    prov = getattr(args, "provider", "claude")
    if remote_conf():
        return remote_auto(prov)
    if server_enabled():
        return 0                   # 枠はサーバーがリクエストごとに選ぶ
    clear_expired_cooldowns()
    if not accounts_of(prov):
        return 0  # 未設定なら何もしない（通常の起動を邪魔しない）
    cur = get_current(prov)
    # 予備で動いていてメインが空いたら戻す。--no-probe（起動前フックの既定）では
    # メインの残量を確かめられないので、戻すのは常駐監視に任せる。
    if not args.no_probe:
        main, _why = main_ready(prov)
        if main and do_load(main, "return to main"):
            print(T(f"[magazine] back to main: {label_of(main)}",
                    f"[magazine] メインに戻しました: {label_of(main)}"))
            return 0
    if cur and cooldown_left(cur) == 0:
        p = probe(cur) if (not args.no_probe and prov == "claude") else None
        ok, why = is_usable(cur, p)
        if ok:
            if args.verbose:
                kind, pct = peak_window(p)
                shown = f"{WINDOW_LABEL.get(kind, kind)} {pct:.0f}%" if pct is not None else "?"
                print(T(f"[magazine] {label_of(cur)}: {shown} — keeping",
                      f"[magazine] {label_of(cur)}: {shown} — そのまま"))
            return 0
        print(T(f"[magazine] {label_of(cur)} is out ({why})", f"[magazine] {label_of(cur)} 上限到達 ({why})"))
    rc = cmd_next(argparse.Namespace(no_probe=args.no_probe, provider=prov))
    if rc == 2 and not getattr(args, "strict", False):
        # 起動前の判定はまだ「上限確定」ではない。残りを使い切らせるため現弾のまま起動する。
        print(T("[magazine] No spare account. Starting on the current one (a real limit will be detected).",
                    "[magazine] 使える予備がありません。現在のアカウントのまま起動します（上限に当たれば検知します）"))
        return 0
    return rc


def cmd_hit(args) -> int:
    """上限ヒットを手動で記録して次弾へ。"""
    if args.alias:
        acct, err = resolve_account(args.alias)
        if not acct:
            print(f"✗ {err}", file=sys.stderr)
            return 1
        cur = acct["slug"]
    else:
        cur = get_current("claude")
    if not cur:
        print(T("✗ Cannot tell which account is active", "✗ 現在使用中のアカウントが不明です"), file=sys.stderr)
        return 1
    resets = None
    kind = args.kind
    p = probe(cur)
    if p["ok"]:
        cand = []
        for k in ("five_hour", "seven_day"):
            blk = p[k] or {}
            if blk.get("pct") is not None:
                cand.append((blk["pct"], k, blk.get("resets_at")))
        cand.sort(reverse=True)
        if cand and (kind is None or cand[0][0] >= 95):
            kind = kind or cand[0][1]
            resets = cand[0][2]
    set_cooldown(cur, kind, resets)
    kind = (state().get("cooldowns") or {}).get(cur, {}).get("kind") or kind
    print(T(f"⛔ marked as limited: {label_of(cur)} ({kind})",
            f"⛔ 上限到達として記録: {label_of(cur)} ({kind})"))
    if server_enabled():
        return 0                   # 次のリクエストから、サーバーが別のアカウントを選ぶ
    return cmd_next(argparse.Namespace(no_probe=False))


# ── statusLine 連携 ─────────────────────────────────────────────────────
def cmd_statusline(args) -> int:
    """Claude Code の statusLine から呼ばれ、rate_limits を live/<session>.json に落とす。"""
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    sid = data.get("session_id") or "unknown"
    rl = data.get("rate_limits") or {}
    cur = get_current("claude")
    if rl:
        os.makedirs(LIVE_DIR, exist_ok=True)
        payload = {"ts": now(), "slug": cur, "session_id": sid}
        for k in ("five_hour", "seven_day"):
            blk = rl.get(k) or {}
            payload[k] = {
                "pct": blk.get("used_percentage"),
                "resets_at": parse_iso(blk.get("resets_at")) or blk.get("resets_at"),
            }
        try:
            write_json(os.path.join(LIVE_DIR, f"{sid}.json"), payload)
        except Exception:
            pass

    # 表示
    parts = []
    used = ((data.get("context_window") or {}).get("used_percentage"))
    if used is not None:
        parts.append(f"Context: {used:.0f}%")
    five = (rl.get("five_hour") or {}).get("used_percentage")
    seven = (rl.get("seven_day") or {}).get("used_percentage")
    if five is not None:
        parts.append(f"5h:{five:.0f}%")
    if seven is not None:
        parts.append(f"7d:{seven:.0f}%")
    effort = ((data.get("effort") or {}).get("level"))
    if effort:
        parts.append(f"effort:{effort}")
    accs = accounts()
    if remote_conf():
        paying = (state().get("remote_paying") or {}).get("claude") or {}
        model_id = str((data.get("model") or {}).get("id") or "").lower()
        hit = next((v for pool, v in paying.items() if pool and pool.lower() in model_id), None) or paying.get("")
        if hit and hit.get("label"):
            parts.append(f"acct:{hit['label']}" if LANG == "en" else f"アカウント:{hit['label']}")
    elif accs and cur:
        slugs = [a["slug"] for a in accs]
        idx = slugs.index(cur) + 1 if cur in slugs else 0
        ready = sum(1 for s_ in slugs if cooldown_left(s_) == 0)
        label = (find_account(cur) or {}).get("label", cur)
        parts.append(f"acct:{label} [{idx}/{len(slugs)}]" if LANG == "en"
                     else f"アカウント:{label} [{idx}/{len(slugs)}]")
    print(" · ".join(parts) if parts else "")
    return 0


def read_live(sid: str) -> dict | None:
    return read_json(os.path.join(LIVE_DIR, f"{sid}.json"), None)


# ── 止まったセッションの検出 / 再開 ─────────────────────────────────────
PROJECTS_DIR = os.path.join(HOME, ".claude", "projects")
STALL_RE = re.compile(
    r"(hit your (?:session|weekly|usage) limit|(?:session|weekly|usage) limit reached|"
    r"Not logged in|Please run /login)", re.I)


def tail_text(path: str, nbytes: int = 60000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - nbytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return ""
    if start:
        nl = data.find(b"\n")
        data = data[nl + 1:] if nl >= 0 else data
    return data.decode("utf-8", "replace")


def session_dir_for(sid: str, cwd: str = None) -> str:
    """~/.claude/projects/<cwd をハイフン化したもの>/<session-id>/ を組み立てる。"""
    cwd = cwd or os.getcwd()
    return os.path.join(PROJECTS_DIR, cwd.replace("/", "-"), sid)


def find_workflow(session_dir: str) -> dict | None:
    """<session>/workflows/scripts/<name>-wf_<runId>.js から再開情報を作る。

    同じセッション ID でも script と transcript が別のプロジェクトディレクトリに
    落ちることがある（cwd 由来のディレクトリ名が実行時と食い違うケース）ため、
    セッション ID をキーに projects 配下を横断して探す。
    """
    sid = os.path.basename(session_dir.rstrip("/"))
    cand_dirs = [session_dir]
    if os.path.isdir(PROJECTS_DIR):
        for proj in os.listdir(PROJECTS_DIR):
            d = os.path.join(PROJECTS_DIR, proj, sid)
            if d not in cand_dirs and os.path.isdir(d):
                cand_dirs.append(d)

    best = None
    for base in cand_dirs:
        sdir = os.path.join(base, "workflows", "scripts")
        if not os.path.isdir(sdir):
            continue
        for fn in os.listdir(sdir):
            m = re.search(r"-(wf_[A-Za-z0-9-]+)\.js$", fn)
            if not m:
                continue
            p = os.path.join(sdir, fn)
            try:
                mt = os.stat(p).st_mtime
            except OSError:
                continue
            if best is None or mt > best["mtime"]:
                best = {"run_id": m.group(1), "script_path": p, "mtime": mt,
                        "name": fn.rsplit("-wf_", 1)[0]}
    if best:
        # journal.jsonl に残っている完了済み agent() は再開時にキャッシュから返る。
        # transcript 側も script と別ディレクトリのことがあるので同様に横断で探す。
        best["cached_agents"] = 0
        for base in cand_dirs:
            jr = os.path.join(base, "subagents", "workflows", best["run_id"], "journal.jsonl")
            if not os.path.exists(jr):
                continue
            try:
                with open(jr, errors="replace", encoding="utf-8") as f:
                    n = sum(1 for l in f if l.strip() and '"type":"result"' in l.replace(" ", ""))
                best["cached_agents"] = max(best["cached_agents"], n)
                best["journal"] = jr
            except OSError:
                pass
    return best


def inspect_session(path: str) -> dict | None:
    txt = tail_text(path)
    if not txt:
        return None
    rows = []
    for line in txt.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    if not rows:
        return None

    # 末尾の assistant テキストが上限/未ログインなら「止まっている」
    stalled_by = None
    for r in reversed(rows[-12:]):
        if r.get("type") != "assistant":
            continue
        c = (r.get("message") or {}).get("content")
        texts = []
        if isinstance(c, str):
            texts = [c]
        elif isinstance(c, list):
            texts = [x.get("text", "") for x in c if isinstance(x, dict)]
        joined = " ".join(t for t in texts if t)
        m = STALL_RE.search(joined)
        if m:
            stalled_by = m.group(0)
        break

    cwd = next((r["cwd"] for r in reversed(rows) if r.get("cwd")), None)
    ts = next((r["timestamp"] for r in reversed(rows) if r.get("timestamp")), None)
    last_user = None
    for r in reversed(rows):
        if r.get("type") != "user":
            continue
        c = (r.get("message") or {}).get("content")
        t = c if isinstance(c, str) else " ".join(
            x.get("text", "") for x in (c or []) if isinstance(x, dict) and x.get("type") == "text")
        if t and not t.lstrip().startswith("<"):
            last_user = t.strip()[:100]
            break

    sid = os.path.basename(path)[:-6]
    sess_dir = path[:-6]
    return {
        "session_id": sid,
        "path": path,
        "cwd": cwd,
        "mtime": os.stat(path).st_mtime,
        "timestamp": ts,
        "last_user": last_user,
        "stalled_by": stalled_by,
        "workflow": find_workflow(sess_dir),
    }


def scan_sessions(hours: float = 24.0, stalled_only: bool = True) -> list:
    cutoff = now() - hours * 3600
    out = []
    if not os.path.isdir(PROJECTS_DIR):
        return out
    for proj in os.listdir(PROJECTS_DIR):
        pdir = os.path.join(PROJECTS_DIR, proj)
        if not os.path.isdir(pdir):
            continue
        for fn in os.listdir(pdir):
            if not fn.endswith(".jsonl"):
                continue
            path = os.path.join(pdir, fn)
            try:
                if os.stat(path).st_mtime < cutoff:
                    continue
            except OSError:
                continue
            info = inspect_session(path)
            if info and (info["stalled_by"] or not stalled_only):
                out.append(info)
    out.sort(key=lambda x: -x["mtime"])
    return out


def wf_resume_prompt(wf: dict) -> str:
    return (
        f"直前の Workflow が使用上限で中断しました。同じ作業を最初からやり直さず、"
        f"Workflow ツールを scriptPath=\"{wf['script_path']}\"、"
        f"resumeFromRunId=\"{wf['run_id']}\" で呼び出して続きから再開してください。"
        f"完了済みの agent() 呼び出しはキャッシュから返るので再実行されません。"
    )


def cmd_stalled(args) -> int:
    sessions = scan_sessions(args.hours, stalled_only=not args.all)
    if not sessions:
        print(T(f"No sessions stopped by a limit in the last {args.hours:.0f}h.",
                f"直近 {args.hours:.0f}h に上限で止まったセッションはありません。"))
        return 0
    print(T(f"Sessions stopped by a limit or login error: {len(sessions)}\n",
            f"上限などで止まっているセッション: {len(sessions)} 件\n"))
    for i, s in enumerate(sessions, 1):
        when = (s["timestamp"] or "")[:19].replace("T", " ")
        print(f"{i}. {s['session_id']}")
        print(f"   cwd    : {s['cwd'] or '?'}")
        print(T(f"   reason : {s['stalled_by'] or 'unknown'}   last {when}",
                f"   停止   : {s['stalled_by'] or '(不明)'}   最終 {when}"))
        if s["last_user"]:
            print(T(f"   task   : {s['last_user']}", f"   最後の指示: {s['last_user']}"))
        if s["workflow"]:
            wf = s["workflow"]
            cached = wf.get("cached_agents") or 0
            saved = (T(f"{cached} completed agent results in journal", f"完了 {cached} エージェント分はキャッシュ再利用")
                     if cached else T("no cached results", "キャッシュなし"))
            print(f"   ⚙ workflow: {wf['name']}  runId={wf['run_id']}  → {saved}")
        print(T(f"   resume : mag resume {s['session_id']}", f"   再開   : mag resume {s['session_id']}"))
        print()
    return 0


def cmd_resume(args) -> int:
    """上限で止まったセッションを開き直す。

    ここでは端末を横取りしない。使えるアカウントを選び、作業ディレクトリへ移り、
    素の claude を exec するだけ。中断した workflow があれば、続きから再開させる
    一言を最初のプロンプトとして渡す。
    """
    target = args.session
    sessions = scan_sessions(args.hours, stalled_only=False)
    hit = next((s for s in sessions if s["session_id"].startswith(target)), None)
    if not hit:
        print(T(f"✗ session {target} not found (last {args.hours:.0f}h)",
                f"✗ セッション {target} が見つかりません（直近 {args.hours:.0f}h）"), file=sys.stderr)
        return 1

    wf = hit["workflow"]
    if wf and not args.no_workflow:
        cached = wf.get("cached_agents") or 0
        print(T("⚙ Found an interrupted workflow:", "⚙ 中断した workflow を検出しました:"))
        print(f"   name  : {wf['name']}")
        print(f"   runId : {wf['run_id']}")
        print(T(f"   cached: {cached} finished agent(s) will replay instead of re-running",
                f"   再利用: 完了済み {cached} エージェントは再実行されません"))

    if hit["cwd"] and os.path.isdir(hit["cwd"]):
        os.chdir(hit["cwd"])
        print(f"cd {hit['cwd']}")

    prompt = wf_resume_prompt(wf) if (wf and not args.no_workflow) else (args.prompt or "")
    argv = [find_claude_bin(), "--resume", hit["session_id"]] + ([prompt] if prompt else [])

    if args.dry_run:
        print("[dry-run] " + " ".join(argv[:3]) + (" <workflow 再開の一言>" if prompt else ""))
        if prompt:
            print("[dry-run] 投入プロンプト:")
            print(prompt)
        return 0

    # 起動前に使えるアカウントへ寄せる（ネットワークは叩かない）
    cmd_auto(argparse.Namespace(no_probe=True, provider="claude", verbose=False))
    # 擬似端末を挟まず、このプロセスを claude に置き換える
    try:
        os.execvp(argv[0], argv)
    except OSError as e:
        print(T(f"✗ could not start claude: {e}", f"✗ claude を起動できません: {e}"), file=sys.stderr)
        return 1


# ── 常駐ホットスワップ ──────────────────────────────────────────────────
def notify(title: str, msg: str) -> None:
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{msg}" with title "{title}" sound name "Submarine"'],
            capture_output=True, timeout=5)
    except Exception:
        pass


def switch_grace_ok(ts: float, provider: str = "claude", grace: float = 45.0) -> bool:
    """切り替え直後の測定値を信用してよいか。

    Claude Code は直近のAPI応答に付いてきた rate_limits を保持しているので、
    アカウントを入れ替えた直後のしばらくは「前のアカウントの数値」を報告し続ける。
    それを新しいアカウントの数値として扱うと、切り替えた先を即座に上限扱いして
    しまう（実際にそれで無限に切り替わる不具合を出した）。
    """
    last = (state().get("last_switch_by") or {}).get(provider) or 0
    return ts >= last + grace


def set_cooldown_verified(slug: str, kind: str, resets_at=None, source: str = "") -> bool:
    """間接的なシグナルで上限扱いにする前に、本人の実測で裏を取る。

    statusLine 由来の数値は「誰の数値か」を取り違えうる。裏取りせずに
    cooldown を張ると、まだ余裕のあるアカウントを外してしまう。
    """
    p = probe(slug)
    if manually_selected(slug):
        pct = (p.get(kind) or {}).get("pct")
        # Old sessions may still report a different account's limits. For an
        # explicit choice, require this account's own measurement of 100%.
        if not p.get("ok") or pct is None or pct < 100.0:
            log(f"cooldown 見送り: {slug} は手動選択中、実測100%を未確認（{source}）")
            return False
    if p.get("ok"):
        blk = p.get(kind) or {}
        pct = blk.get("pct")
        th = config().get(f"{kind}_threshold", 99.5)
        if pct is not None and pct < th - 5:
            log(f"cooldown 見送り: {slug} は実測 {pct:.0f}%（{source} の申告と不一致）")
            return False
        if blk.get("resets_at"):
            resets_at = blk["resets_at"]
    set_cooldown(slug, kind, resets_at)
    return True


def live_worst(max_age: float = 120.0) -> dict | None:
    """稼働中セッションの statusLine から届いた使用率のうち、最も逼迫したものを返す。"""
    if not os.path.isdir(LIVE_DIR):
        return None
    cur = get_current("claude")
    worst = None
    for fn in os.listdir(LIVE_DIR):
        if not fn.endswith(".json"):
            continue
        d = read_json(os.path.join(LIVE_DIR, fn), None)
        if not d or now() - d.get("ts", 0) > max_age:
            continue
        if cur and d.get("slug") and d["slug"] != cur:
            continue
        if not switch_grace_ok(d.get("ts", 0)):
            continue      # 切替直後は前のアカウントの数値が残っている
        for k in ("five_hour", "seven_day"):
            pct = (d.get(k) or {}).get("pct")
            if pct is None:
                continue
            if worst is None or pct > worst["pct"]:
                worst = {"kind": k, "pct": pct, "resets_at": (d.get(k) or {}).get("resets_at")}
    return worst


def live_peak_pct(max_age: float = 120.0) -> float | None:
    """現用アカウントの直近の使用率（報告された枠のうち最も高いもの。statusLine 由来）。

    以前は 5 時間枠だけを見ていたが、Claude のサブスクは 5 時間枠を返さなくなった。
    5 時間枠だけを見続けると、週次が上限に近づいても監視間隔が縮まらず、
    次のアカウントの事前確認も走らない。
    """
    if not os.path.isdir(LIVE_DIR):
        return None
    cur = get_current("claude")
    best = None
    for fn in os.listdir(LIVE_DIR):
        if not fn.endswith(".json"):
            continue
        d = read_json(os.path.join(LIVE_DIR, fn), None)
        if not d or now() - d.get("ts", 0) > max_age:
            continue
        if cur and d.get("slug") and d["slug"] != cur:
            continue
        for k in ("five_hour", "seven_day"):
            pct = (d.get(k) or {}).get("pct")
            if pct is not None and (best is None or pct > best):
                best = pct
    return best


def already_warmed(target: str) -> bool:
    """今の現用アカウントの「在任期間」中に、この弾はもう検証済みか。"""
    s = state()
    w = (s.get("warm") or {}).get(target)
    if not w:
        return False
    return w.get("for_since") == s.get("last_switch", 0)


def mark_warmed(target: str, ok: bool, msg: str) -> None:
    with edit_state() as s:
        warm = s.setdefault("warm", {})
        warm[target] = {
            "at": now(), "ok": ok, "msg": msg, "for_since": s.get("last_switch", 0),
        }
        # 外した弾の検証結果が残ると、doctor に出ない名前の NG が並んで紛らわしい
        known = {a["slug"] for a in accounts()}
        for slug in [k for k in warm if k not in known]:
            del warm[slug]


def warm_account(slug: str) -> tuple[bool, str]:
    """次弾に軽いクエリを1発投げて事前検証する。

    CLAUDE_CODE_OAUTH_TOKEN を使い、現用 Keychain スロットには一切触れない
    （＝今動いている稼働中セッションに影響しない）。狙いは2つ:
      - 認証切れ・失効などを実際に使う前に検出する
      - 凍結・プラン解約など、残量 API には出ない理由で使えないことを先に知る
    """
    oauth = stored_oauth(slug)
    if not oauth:
        return False, T("no stored credential in keychain", "Keychain に認証情報がありません")
    try:
        oauth = ensure_fresh(slug, oauth)
    except Limited:
        # トークン更新側の 429。推論の可否とは別物なので cooldown は張らない。
        return False, T("token refresh got 429 (retry later)", "トークン更新が429（時間をおいて再試行）")
    except Exception as e:
        return False, f"refresh 失敗: {e}"

    cfg = config()
    env = dict(os.environ)
    env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth["accessToken"]
    env.pop("ANTHROPIC_API_KEY", None)
    try:
        r = subprocess.run(
            [find_claude_bin(), "--model", cfg["warm_model"], "--no-session-persistence",
             "-p", "OK とだけ返してください"],
            env=env, capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False, T("timed out", "タイムアウト")
    except FileNotFoundError:
        return False, T("claude command not found", "claude コマンドが見つかりません")

    out = ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode != 0 or re.search(r"not logged in|invalid.?api|expired|revoked|/login", out, re.I):
        return False, out[:150] or f"exit={r.returncode}"
    return True, "ok"


def hotswap(kind: str, reason: str, resets_at=None) -> bool:
    """稼働中のプロセスには触れず、Keychain の弾だけを入れ替える。"""
    cur = get_current("claude")
    if cur:
        # 申告されただけでは外さない。本人の実測と突き合わせてから上限扱いにする。
        if not set_cooldown_verified(cur, kind,
                                     resets_at if isinstance(resets_at, (int, float)) else None,
                                     source=reason):
            return False
    slug, report = next_slug(cur, probe_all=True)
    if not slug:
        bslug, when = soonest_reset()
        log(f"hotswap: 全弾切れ ({reason})")
        notify("🔫 claude-magazine", f"全弾切れ。最短復帰 {fmt_when(when)}")
        return False
    if not do_load(slug, f"hotswap: {reason}"):
        log(f"hotswap failed: {cur} → {slug} ({reason})")
        return False
    label = (find_account(slug) or {}).get("label", slug)
    log(f"hotswap: {cur} → {slug} ({reason})")
    notify("🔫 claude-magazine", f"{reason} → {label} に装填しました（セッションはそのまま継続）")
    return True


# ── 中継（relay）: 利用枠だけを予備アカウントへ ─────────────────────────
# Keychain は常にメインのまま置き、Claude Code の会話リクエスト
# （POST /v1/messages）の認証だけを、いま枠を使っている予備のものへ差し替える。
# Artifact・Remote Control・プラグインなど、それ以外の通信は本体のログイン
# （＝メイン）のまま通るので、アカウントに残るものはメインに集まる。
#
# 仕組み: Claude Code に HTTPS_PROXY でこの中継を使わせる。api.anthropic.com
# への接続だけは、名前制約付きのローカル CA（api.anthropic.com 以外には使えない）
# で TLS を受けて中身を見る。CA は NODE_EXTRA_CA_CERTS で Claude Code だけに信頼させる。
# 設定の環境変数は Claude Code が起動するコマンドにも引き継がれるので、
# 接続元が Claude Code 本体のときだけ開き、それ以外（curl・Python など）は
# 中身を見ずにトンネルする。ANTHROPIC_BASE_URL を使わないのは、使うと
# Claude Code が Remote Control などを無効にするため（実測）。
RELAY_DIR = os.path.join(ROOT, "relay")
RELAY_HOST = "api.anthropic.com"
RELAY_SWAP_PREFIX = "/v1/messages"
RELAY_NO_PROXY = ("localhost", "127.0.0.1", "::1")


def relay_port() -> int:
    return int(config().get("relay_port") or 47821)


def relay_url() -> str:
    return f"http://127.0.0.1:{relay_port()}"


def relay_state() -> dict:
    return state().get("relay") or {}


def relay_enabled() -> bool:
    return bool(relay_state().get("enabled"))


def relay_ca_path() -> str:
    return os.path.join(RELAY_DIR, "ca.pem")


def _openssl() -> str | None:
    return shutil.which("openssl")


def relay_certs_ready() -> bool:
    return all(os.path.exists(os.path.join(RELAY_DIR, f)) for f in ("ca.pem", "leaf.pem", "leaf.key"))


def relay_make_certs() -> None:
    """api.anthropic.com 専用のローカル CA とサーバー証明書を作る。

    CA には名前制約を付け、api.anthropic.com 以外の証明書には使えないようにする。
    署名が済んだら CA の秘密鍵は消す（この CA で新しい証明書を作れる者を残さない）。
    どちらも 10 年有効。作り直すと動いているセッションが新しい CA を知らないので、
    期限前に作り直すことはしない。
    """
    ssl_bin = _openssl()
    if not ssl_bin:
        raise RuntimeError(T("openssl command not found", "openssl コマンドが見つかりません"))
    os.makedirs(RELAY_DIR, exist_ok=True)
    harden_path(RELAY_DIR, 0o700)
    work = os.path.join(RELAY_DIR, f".new-{os.getpid()}")
    os.makedirs(work, exist_ok=True)
    try:
        def run(*cmd):
            r = subprocess.run([ssl_bin, *cmd], cwd=work, capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"openssl {cmd[0]}: {(r.stderr or r.stdout).strip()[-200:]}")

        run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
            "-days", "3650", "-subj", "/CN=magazine relay (api.anthropic.com only)",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-addext", f"nameConstraints=critical,permitted;DNS:{RELAY_HOST}")
        run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "leaf.key", "-out", "leaf.csr",
            "-subj", f"/CN={RELAY_HOST}")
        with open(os.path.join(work, "leaf.ext"), "w") as f:
            f.write(f"subjectAltName=DNS:{RELAY_HOST}\nbasicConstraints=critical,CA:FALSE\n"
                    "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
        run("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
            "-out", "leaf.pem", "-days", "3650", "-extfile", "leaf.ext")
        for name in ("leaf.key",):
            harden_path(os.path.join(work, name), 0o600)
        for name in ("ca.pem", "leaf.pem", "leaf.key"):
            os.replace(os.path.join(work, name), os.path.join(RELAY_DIR, name))
    finally:
        shutil.rmtree(work, ignore_errors=True)   # ca.key もここで消える
    log("relay: 証明書を作成しました")


# ── 接続元が Claude Code 本体か ──
def _peer_pid(client_port: int, timeout: float = 5.0) -> int | None:
    """127.0.0.1:client_port から中継へ繋いできたプロセスの PID。"""
    me = os.getpid()
    if sys.platform.startswith("linux"):
        want = f":{client_port:04X}"
        inode = None
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(table) as f:
                    next(f, None)
                    for line in f:
                        cols = line.split()
                        if len(cols) > 9 and cols[1].endswith(want) and cols[3] == "01":
                            inode = cols[9]
                            break
            except OSError:
                continue
            if inode:
                break
        if not inode:
            return None
        target = f"socket:[{inode}]"
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or int(pid) == me:
                continue
            fd_dir = f"/proc/{pid}/fd"
            try:
                for fd in os.listdir(fd_dir):
                    if os.readlink(os.path.join(fd_dir, fd)) == target:
                        return int(pid)
            except OSError:
                continue
        return None
    try:
        out = subprocess.run(["lsof", "-nP", f"-iTCP@127.0.0.1:{client_port}", "-sTCP:ESTABLISHED", "-Fp"],
                             capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit() and int(line[1:]) != me:
            return int(line[1:])
    return None


def _pid_command(pid: int, timeout: float = 5.0) -> str:
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return ""
    try:
        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=timeout).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def is_claude_command(cmd: str) -> bool:
    """コマンドラインが Claude Code 本体か（ネイティブ版・npm 版の両方）。"""
    if not cmd:
        return False
    exe = os.path.basename(cmd.split()[0])
    return (exe == "claude" or "/claude/versions/" in cmd
            or "@anthropic-ai/claude-code" in cmd or "/claude-code/cli.js" in cmd)


# 接続元を調べる lsof / ps の待ち時間。1 回目で答えが出なければ、長く待ってもう 1 回。
RELAY_PEER_TIMEOUTS = (5.0, 15.0)
_PEER_NOTED: dict = {}


def relay_peer_kind(client_port: int) -> tuple[str, str]:
    """接続元が "claude"（Claude Code 本体）、"other"（ほかのプログラム）、"unknown"（調べられない）か。

    lsof / ps は、PC が混んでいると時間切れになる。答えが出ないのは「Claude Code ではない」とは
    違うので、分けて返す。
    """
    for timeout in RELAY_PEER_TIMEOUTS:
        pid = _peer_pid(client_port, timeout)
        cmd = _pid_command(pid, timeout) if pid else ""
        if cmd:
            return ("claude" if is_claude_command(cmd) else "other"), cmd
    return "unknown", ""


def _peer_note(why: str, text: str) -> None:
    """そのまま通した・決め打ちした接続を、理由ごとに 1 時間に 1 回、件数を添えて残す。"""
    count, at = _PEER_NOTED.get(why, (0, 0.0))
    count += 1
    if now() - at > 3600:
        log(f"relay: {text}（前回の記録から {count} 件）")
        count, at = 0, now()
    _PEER_NOTED[why] = (count, at)


def relay_peer_is_claude(client_port: int) -> bool:
    """この接続の会話を中継で開いてよいか（Claude Code 本体からか）。

    調べられなかった接続は Claude Code として扱う。ここへ繋いでくるのは、中継を HTTPS_PROXY に
    入れた Claude Code がほとんどで、そのまま通すと会話が黙ってこの PC のログインの枠で送られる
    （そのログインが上限なら 429 で止まる）。2026-12-09 に、PC が混んでいる時間に複数の会話が
    この PC のログインの 429 でまとめて止まり、中継にもサーバーにも記録が無かった。記録を残さずに
    素通しする経路はここだけだった。ほかのプログラムを開いてしまった場合は、証明書のエラーで
    失敗するので気づける。
    """
    kind, cmd = relay_peer_kind(client_port)
    if kind == "unknown":
        _peer_note("unknown", "接続元を確かめられなかった（lsof / ps が時間切れ）ので、Claude Code として扱いました")
        return True
    if kind == "other":
        exe = os.path.basename(cmd.split()[0])
        _peer_note(f"other:{exe}", f"Claude Code 以外（{exe}）からの接続は、開かずにそのまま通しました")
        return False
    return True


# ── 差し替えの判断 ──
class OwnLogin:
    """届いた認証が、この PC のログインのものかを見分ける。

    ログインのトークンは入れ替わる。入れ替わった後も、古い方を持ったまま送ってくる
    セッションがありうる。どちらもこの PC のログインなので、少し前までログインだった
    トークンも本人のものとして扱う。ログインを読めなかったとき（キーチェーンが
    一時的に応答しない）は、覚えているものを使い続ける。どちらも、見分けに失敗すると
    会話が黙って別の経路（この PC のログインの枠）へ流れるため。
    """

    RECHECK = 1.0
    KEEP = 12 * 3600.0

    def __init__(self, read):
        self._read = read              # いまのログインの access token を返す。読めなければ None
        self._lock = threading.Lock()
        self._live = None
        self._old = {}                 # 入れ替わる前のトークン -> 入れ替わりに気づいた時刻
        self._at = 0.0                 # 最後に読みに行った時刻
        self._noted = set()

    def _was(self, token: str) -> bool:
        if now() - self._old.get(token, 0.0) >= self.KEEP:
            return False
        if token not in self._noted:
            self._noted.add(token)
            log("relay: 入れ替わる前のログインで送られた会話も、この PC のログインとして扱います")
        return True

    def has(self, token: str) -> bool:
        with self._lock:
            if token == self._live:
                return True
            if now() - self._at < self.RECHECK:
                return self._was(token)
            self._at = now()
        try:
            live = self._read()
        except Exception:
            live = None
        with self._lock:
            if live and live != self._live:
                if self._live:
                    self._old[self._live] = now()
                self._live = live
                self._old.pop(live, None)
            self._old = {t: at for t, at in self._old.items() if now() - at < self.KEEP}
            self._noted &= set(self._old)
            return token == self._live or self._was(token)


class RelayAuth:
    """会話リクエストの認証を、どのトークンに差し替えるか決める。

    差し替えるのは、届いた認証が Keychain のログイン（メイン）そのものの時だけ。
    別のトークン（事前確認用の CLAUDE_CODE_OAUTH_TOKEN など）は、送り主が
    わざわざ選んだものなので触らない。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._own = OwnLogin(lambda: (current_oauth() or {}).get("accessToken"))
        self._tokens = {}                 # slug -> (accessToken, 期限)
        self._warned = {}

    def _is_live(self, token: str) -> bool:
        return self._own.has(token)

    def token_for(self, slug: str) -> str | None:
        with self._lock:
            hit = self._tokens.get(slug)
        if hit and hit[1] - now() > 120:
            return hit[0]
        oauth = stored_oauth(slug)
        if not oauth:
            return None
        oauth = ensure_fresh(slug, oauth)
        exp = (oauth.get("expiresAt") or 0) / 1000.0
        if not oauth.get("accessToken") or (exp and exp <= now()):
            return None
        with self._lock:
            self._tokens[slug] = (oauth["accessToken"], exp or now() + 300)
        return oauth["accessToken"]

    def replacement(self, bearer: str | None) -> str | None:
        """差し替え先のトークン。差し替えないなら None。"""
        if not bearer or not relay_enabled():
            return None
        cur, main = get_current("claude"), main_slug("claude")
        if not cur or not main or cur == main:
            return None
        if not self._is_live(bearer):
            return None
        try:
            tok = self.token_for(cur)
        except Exception as e:   # 予備が使えないときは、止めずにメインのまま通す
            tok, err = None, e
        else:
            err = None
        if not tok:
            if now() - self._warned.get(cur, 0) > 3600:
                self._warned[cur] = now()
                log(f"relay: {cur} の認証を用意できず、メインのまま通しました ({err or 'no token'})")
                notify("🔫 claude-magazine",
                       f"{label_of(cur)} の認証が使えないため、メインの枠で送信しています")
            return None
        return tok


def rewrite_request_head(head: bytes, auth: RelayAuth) -> tuple[bytes, dict, bool]:
    """リクエストの頭（リクエスト行＋ヘッダー）を必要なら書き換える。

    返り値: (送る頭, 小文字ヘッダー辞書, 差し替えたか)
    """
    text = head.decode("latin-1")
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    method, path = (parts + ["", ""])[:2]
    hdr = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            hdr[k.strip().lower()] = v.strip()
    swapped = False
    if method == "POST" and path.startswith(RELAY_SWAP_PREFIX):
        bearer = hdr.get("authorization", "")
        bearer = bearer[7:] if bearer.lower().startswith("bearer ") else None
        new = auth.replacement(bearer)
        if new:
            for i, ln in enumerate(lines):
                if i and ln.lower().startswith("authorization:"):
                    lines[i] = f"Authorization: Bearer {new}"
                    swapped = True
            head = "\r\n".join(lines).encode("latin-1")
    return head, hdr, swapped


# ── 中継の配線 ──
def _recv_head(sock, buf: bytes, limit: int = 256 * 1024) -> tuple[bytes | None, bytes]:
    while b"\r\n\r\n" not in buf:
        if len(buf) > limit:
            raise ValueError("request head too large")
        chunk = sock.recv(65536)
        if not chunk:
            return None, buf
        buf += chunk
    i = buf.index(b"\r\n\r\n") + 4
    return buf[:i], buf[i:]


def _pipe(src, dst) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except (OSError, ValueError):
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _send_body_exact(src, dst, buf: bytes, n: int) -> bytes:
    head = buf[:n]
    dst.sendall(head)
    n -= len(head)
    buf = buf[len(head):]
    while n > 0:
        data = src.recv(min(65536, n))
        if not data:
            raise EOFError
        dst.sendall(data)
        n -= len(data)
    return buf


def _send_body_chunked(src, dst, buf: bytes) -> bytes:
    def line():
        nonlocal buf
        while b"\r\n" not in buf:
            data = src.recv(65536)
            if not data:
                raise EOFError
            buf += data
        ln, buf = buf.split(b"\r\n", 1)
        dst.sendall(ln + b"\r\n")
        return ln

    while True:
        size = int(line().split(b";")[0].strip() or b"0", 16)
        if size == 0:
            while line():       # トレーラーを空行まで
                pass
            return buf
        buf = _send_body_exact(src, dst, buf, size + 2)


def relay_forward_requests(client, upstream, auth, buf: bytes = b"", rewrite=None) -> None:
    """クライアント→上流の向きを、リクエスト単位で読みながら流す。

    上流→クライアントは中身を変えないので、別スレッドでそのまま流す。
    こちら向きだけリクエストの区切りを追い、頭だけ書き換える。
    """
    while True:
        head, buf = _recv_head(client, buf)
        if head is None:
            return
        head, hdr, _swapped = rewrite(head) if rewrite else rewrite_request_head(head, auth)
        upstream.sendall(head)
        if "upgrade" in hdr.get("connection", "").lower():
            if buf:
                upstream.sendall(buf)
            _pipe(client, upstream)
            return
        if "chunked" in hdr.get("transfer-encoding", "").lower():
            buf = _send_body_chunked(client, upstream, buf)
        elif hdr.get("content-length"):
            buf = _send_body_exact(client, upstream, buf, int(hdr["content-length"]))


def _relay_close(sock) -> None:
    if sock is not None:
        # close alone need not wake a thread blocked in recv on this socket.
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()


def _relay_health_id(prov: str) -> bytes:
    root = hashlib.sha256(os.path.realpath(ROOT).encode()).hexdigest()[:16]
    return f"X-Magazine-Relay: {prov}/{root}".encode()


def _relay_health_reply(client, head: bytes, prov: str) -> bool:
    if head.split(b"\r\n", 1)[0] != b"GET /_magazine/health HTTP/1.1":
        return False
    client.sendall(b"HTTP/1.1 200 OK\r\n" + _relay_health_id(prov) +
                   b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    return True


def _relay_is_health_check(client) -> bool:
    """届いた要求が生存確認かどうかを、読み取らずに先頭だけ見て答える。"""
    try:
        client.settimeout(2)
        return client.recv(64, socket.MSG_PEEK).startswith(b"GET /_magazine/health ")
    except OSError:
        return False


def _relay_is_listening(port: int, prov: str, timeout: float) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as client:
            client.sendall(b"GET /_magazine/health HTTP/1.1\r\nHost: localhost\r\n\r\n")
            head, _rest = _recv_head(client, b"")
            return bool(head and _relay_health_id(prov) in head.split(b"\r\n"))
    except (OSError, ValueError):
        return False


def fd_limit(want: int) -> int:
    """このプロセスが開けるファイル数の上限を want まで引き上げ、実際の上限を返す。"""
    try:
        import resource
    except ImportError:
        return want                    # Windows: この上限は無い
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (ValueError, OSError):
        return 256
    goal = want if hard == resource.RLIM_INFINITY else min(hard, want)
    if soft != resource.RLIM_INFINITY and soft < goal:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (goal, hard))
            soft = goal
        except (ValueError, OSError):
            pass
    return want if soft == resource.RLIM_INFINITY else soft


class RelayServer:
    # HTTPS_PROXY は Claude Code のすべての通信（会話のほか MCP・計測・更新確認）をここへ通し、
    # 接続は張ったまま保たれる。セッションを数十個開くと 64 本はすぐ埋まり、埋まると生存確認にも
    # 答えられなかった（2026-12-09、起動から 4 分で 64 本に達した）。
    MAX_CONNECTIONS = 1024
    MAX_WAITING = 128           # 上限に達したとき、空きを待たせておく接続の数
    WAIT_FOR_SLOT = 30.0        # 空きを待たせる秒数。過ぎたら閉じる（相手が繋ぎ直す）
    FD_WANT = 8192              # このプロセスが開けるファイル数（macOS が許すのは 10240 まで）
    FD_SHARES = 2               # 同じプロセスで動く中継の数（Claude Code と Codex）で分ける
    FDS_PER_CONNECTION = 4      # 手元の相手、直接の上流、magazine server、余裕 1
    FULL_NOTE_EVERY = 600.0
    host = "127.0.0.1"

    def __init__(self, port: int, auth: RelayAuth | None = None):
        self.port = port
        self.auth = auth or RelayAuth()
        self.sock = None
        self.thread = None
        self._server_ctx = None
        # 上限を引き上げられなかったとき（256 のまま）は 32 本になる
        room = fd_limit(self.FD_WANT) // self.FD_SHARES
        self.limit = max(1, min(self.MAX_CONNECTIONS, room // self.FDS_PER_CONNECTION))
        self._slots = threading.BoundedSemaphore(self.limit)
        self._waiting = threading.BoundedSemaphore(max(1, min(self.MAX_WAITING, self.limit)))
        self._full_noted = 0.0

    def server_ctx(self):
        if self._server_ctx is None:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(os.path.join(RELAY_DIR, "leaf.pem"), os.path.join(RELAY_DIR, "leaf.key"))
            ctx.set_alpn_protocols(["http/1.1"])
            self._server_ctx = ctx
        return self._server_ctx

    def start(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock = s
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((self.host, self.port))
            s.listen(128)
            s.settimeout(0.5)
            self.server_ctx()        # 証明書の不備はここで分かるようにする
            self.thread = threading.Thread(target=self._accept_loop, args=(s,), name="mag-relay", daemon=True)
            self.thread.start()
        except Exception:
            self.stop()
            raise
        log(f"relay: {self.host}:{self.port} で待ち受け開始")

    def stop(self) -> None:
        s = self.sock
        self.sock = None
        _relay_close(s)
        if self.thread and self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(2)

    def alive(self) -> bool:
        return bool(self.sock and self.thread and self.thread.is_alive())

    def _accept_loop(self, listener) -> None:
        try:
            while self.sock is listener:
                # 上限に達していても受け取る: 生存確認には答え、ほかは空きを待たせる。
                # 受け取らずに待たせると、生存確認が時間切れになり「中継が死んだ」と見なされる。
                dispatched = held = False
                c = None
                try:
                    c, addr = listener.accept()
                    held = self._slots.acquire(blocking=False)     # 届いた順に枠を渡す
                    threading.Thread(target=self._serve_client, args=(c, addr, listener, held),
                                     daemon=True).start()
                    dispatched = True
                except socket.timeout:
                    continue
                except OSError:
                    break
                except RuntimeError:      # スレッドをこれ以上作れない: この接続だけ諦める
                    continue
                finally:
                    if not dispatched:
                        _relay_close(c)
                        if held:
                            self._slots.release()
        finally:
            # A failed accept must not leave a dead listener occupying the port.
            if self.sock is listener:
                self.sock = None
            _relay_close(listener)

    def _serve_client(self, client, addr, listener=None, held=None) -> None:
        if held is None:
            held = self._slots.acquire(blocking=False)
        try:
            if not held:
                if _relay_is_health_check(client):
                    self._handle(client, addr)
                    return
                held = self._wait_for_slot(listener)
                if not held:
                    return
            self._handle(client, addr)
        finally:
            _relay_close(client)
            if held:
                self._slots.release()

    def _wait_for_slot(self, listener) -> bool:
        """空きが出るまで待つ。待つ接続が多すぎる、待ちきれない、中継が止まった、のときは False。"""
        if not self._waiting.acquire(blocking=False):
            return False
        try:
            if now() - self._full_noted > self.FULL_NOTE_EVERY:
                self._full_noted = now()
                log(f"relay: 同時接続が上限（{self.limit} 本）に達しました。空くまで新しい接続を待たせます")
            until = time.monotonic() + self.WAIT_FOR_SLOT
            while self.sock is listener and time.monotonic() < until:
                if self._slots.acquire(timeout=0.5):
                    return True
            return False
        finally:
            self._waiting.release()

    def _handle(self, client, addr) -> None:
        upstream = None
        try:
            client.settimeout(30)
            head, rest = _recv_head(client, b"")
            if not head:
                return
            if _relay_health_reply(client, head, "claude"):
                return
            parts = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
            if len(parts) < 2 or parts[0] != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            host, _, port = parts[1].rpartition(":")
            host, port = host.strip("[]"), int(port or 443)
            try:
                upstream = socket.create_connection((host, port), timeout=30)
            except OSError:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            client.settimeout(None)
            upstream.settimeout(None)
            if host == RELAY_HOST and port == 443 and relay_enabled() and relay_peer_is_claude(addr[1]):
                self._intercept(client, upstream, rest)
            else:
                if rest:
                    upstream.sendall(rest)
                back = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
                back.start()
                _pipe(client, upstream)
                back.join(30)
        except Exception as e:
            log(f"relay: 接続処理エラー: {type(e).__name__}: {e}")
        finally:
            _relay_close(client)
            _relay_close(upstream)

    def _intercept(self, client, upstream_raw, rest: bytes) -> None:
        tls_client = tls_up = None
        try:
            if rest:
                # TLS が始まる前にデータが来ることはない（CONNECT の応答待ちのはず）
                raise ValueError("unexpected bytes before TLS")
            client.settimeout(30)
            upstream_raw.settimeout(30)
            tls_client = self.server_ctx().wrap_socket(client, server_side=True)
            if remote_conf():
                # magazine server に繋いでいる: 会話だけをサーバーへ回し、ほかは直接送る
                tls_client.settimeout(None)
                first = [upstream_raw]

                def connect_direct():
                    if first:      # CONNECT のときに張った接続。使わずに古くなっていたら張り直す
                        with contextlib.suppress(OSError):
                            return tls_wrap(first.pop(), RELAY_HOST)
                    return tls_wrap(socket.create_connection((RELAY_HOST, 443), timeout=30), RELAY_HOST)
                remote_relay_loop(tls_client, b"", "claude", self.auth._is_live, connect_direct)
                return
            up_ctx = ssl.create_default_context()
            up_ctx.set_alpn_protocols(["http/1.1"])
            tls_up = up_ctx.wrap_socket(upstream_raw, server_hostname=RELAY_HOST)
            tls_client.settimeout(None)
            tls_up.settimeout(None)
            threading.Thread(target=_pipe, args=(tls_up, tls_client), daemon=True).start()
            relay_forward_requests(tls_client, tls_up, self.auth)
        except (OSError, EOFError, ValueError, ssl.SSLError):
            pass
        finally:
            for s in (tls_client, tls_up, client, upstream_raw):
                _relay_close(s)


_RELAY_SERVERS: dict = {}       # "claude" / "codex" -> 動いている中継
_RELAY_FAIL_AT: dict = {}


def relay_supervise() -> None:
    """専用の relay サービスで、有効な中継を起動し、無効になった中継を止める。"""
    tunnel_supervise()
    lend_tick()
    for prov, want, make, who in (
            ("claude", relay_enabled(), lambda: RelayServer(relay_port()), "Claude Code"),
            ("codex", codex_relay_enabled(), lambda: CodexRelayServer(codex_relay_port()), "Codex"),
            ("server", server_enabled(), lambda: MagServer(*server_addr()), "magazine server")):
        srv = _RELAY_SERVERS.get(prov)
        if srv and prov == "server" and want and (srv.host, srv.port) != server_addr():
            srv.stop()                    # 待ち受け先を変えたら立て直す
            _RELAY_SERVERS.pop(prov, None)
            srv = None
        if want and not (srv and srv.alive()):
            if now() - _RELAY_FAIL_AT.get(prov, 0) < 60:
                continue
            if srv:
                srv.stop()
                _RELAY_SERVERS.pop(prov, None)
            listening = {"claude": relay_listening, "codex": codex_relay_listening,
                         "server": server_listening}[prov]
            if listening(0.2):
                continue
            try:
                srv = make()
                srv.start()
                _RELAY_SERVERS[prov] = srv
            except Exception as e:
                _RELAY_FAIL_AT[prov] = now()
                log(f"relay({prov}): 起動できません: {e}")
                notify("🔫 claude-magazine", f"中継を起動できません（{who} が繋がりません）: {e}")
        elif not want and srv:
            srv.stop()
            _RELAY_SERVERS.pop(prov, None)
            log(f"relay({prov}): 停止しました")


RELAY_SERVICE_LABEL = "com.magazine.relay"
RELAY_SERVICE_UNIT = "magazine-relay.service"
RELAY_START_WAIT = 10.0         # サービスを起動してから待ち受けを待つ秒数
RELAY_SERVICE_ENV = ("MAGAZINE_HOME", "MAGAZINE_LANG", "CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR",
                     "CODEX_HOME", "LANG", "LC_ALL")


def relay_audit(prov: str, operation: str, step: str, result: str) -> None:
    # Operation and result are fixed labels, exit codes or exception classes.
    # Raw commands, settings and exception messages can contain credentials.
    with contextlib.suppress(OSError):
        log(f"relay audit: provider={prov} operation={operation!r} step={step} result={result} pid={os.getpid()}")


def _relay_service_cmd() -> list:
    return [sys.executable, os.path.realpath(__file__), "relay", "serve"]


def _relay_service_env() -> dict:
    env = {k: os.environ[k] for k in RELAY_SERVICE_ENV if os.environ.get(k)}
    # ssh で繋ぐときは、サービスからも ssh と ProxyCommand（cloudflared など）が見つかるようにする。
    # 接続したときの PATH を使う（実行するたびに変わると、そのたびにサービスを入れ直してしまう）。
    path = (remote_conf() or {}).get("path")
    if path:
        env["PATH"] = path
    return env


def _relay_launchd_path() -> str:
    return os.path.expanduser(f"~/Library/LaunchAgents/{RELAY_SERVICE_LABEL}.plist")


def _relay_systemd_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user", RELAY_SERVICE_UNIT)


def _relay_launchd_plist() -> bytes:
    import plistlib
    log_dir = os.path.dirname(LOG_PATH)
    body = {
        "Label": RELAY_SERVICE_LABEL,
        "ProgramArguments": _relay_service_cmd(),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "ThrottleInterval": 5,
        "StandardOutPath": os.path.join(log_dir, "relay.out.log"),
        "StandardErrorPath": os.path.join(log_dir, "relay.err.log"),
    }
    if env := _relay_service_env():
        body["EnvironmentVariables"] = env
    return plistlib.dumps(body)


def _relay_systemd_unit() -> bytes:
    def q(s):
        return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'
    lines = ["[Unit]", "Description=magazine relay — keeps Claude Code / Codex signed in to the main account",
             "", "[Service]", "Type=simple", "ExecStart=" + " ".join(q(a) for a in _relay_service_cmd()),
             "Restart=always", "RestartSec=2"]
    lines += [f"Environment={q(f'{k}={v}')}" for k, v in _relay_service_env().items()]
    lines += ["", "[Install]", "WantedBy=default.target", ""]
    return "\n".join(lines).encode()


def _run(cmd: list, timeout: float = 15) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


def relay_service_kind() -> str | None:
    """中継を常駐させられるサービス管理。無ければ None（中継は使わず、ログインの入れ替えで動く）。"""
    if IS_WINDOWS:
        return None
    if IS_MAC:
        return "launchd" if shutil.which("launchctl") else None
    if shutil.which("systemctl") and _run(["systemctl", "--user", "show-environment"], 5).returncode == 0:
        return "systemd"
    return None


def _write_if_changed(path: str, body: bytes) -> bool:
    try:
        with open(path, "rb") as f:
            if f.read() == body:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
    return True


def relay_service_installed() -> bool:
    kind = relay_service_kind()
    return bool(kind) and os.path.exists(_relay_launchd_path() if kind == "launchd" else _relay_systemd_path())


def relay_service_start() -> str | None:
    """中継サービスを登録して起動する（何度呼んでもよい）。失敗理由を返す。"""
    kind = relay_service_kind()
    if kind is None:
        return T("this system has no launchd or systemd --user to keep the relay running",
                 "この環境には中継を常駐させる仕組み（launchd / systemd --user）がありません")
    if kind == "launchd":
        path = _relay_launchd_path()
        changed = _write_if_changed(path, _relay_launchd_plist())
        domain = f"gui/{os.getuid()}"
        target = f"{domain}/{RELAY_SERVICE_LABEL}"
        loaded = _run(["launchctl", "print", target]).returncode == 0
        if loaded and changed:
            _run(["launchctl", "bootout", target])
            loaded = False
        if loaded:
            r = _run(["launchctl", "kickstart", target])   # 動いていれば何もしない
            return None if r.returncode == 0 else ((r.stderr or r.stdout).strip() or "launchctl kickstart failed")
        r = None
        for _ in range(5):          # bootout 直後は少しのあいだ bootstrap が失敗することがある
            r = _run(["launchctl", "bootstrap", domain, path])
            if r.returncode == 0:
                break
            time.sleep(0.5)
        if r.returncode != 0 and _run(["launchctl", "print", target]).returncode != 0:
            return (r.stderr or r.stdout).strip() or f"launchctl bootstrap: exit {r.returncode}"
        log("relay service: launchd に登録しました")
        return None
    path = _relay_systemd_path()
    if _write_if_changed(path, _relay_systemd_unit()):
        _run(["systemctl", "--user", "daemon-reload"])
        r = _run(["systemctl", "--user", "enable", "--now", RELAY_SERVICE_UNIT])
        if r.returncode == 0:
            log("relay service: systemd に登録しました")
        r = _run(["systemctl", "--user", "restart", RELAY_SERVICE_UNIT])
    else:
        r = _run(["systemctl", "--user", "enable", "--now", RELAY_SERVICE_UNIT])
    if r.returncode != 0:
        return (r.stderr or r.stdout).strip() or f"systemctl: exit {r.returncode}"
    return None


def relay_service_stop(prov: str, operation: str) -> None:
    """中継サービスを止めて登録を外す。"""
    kind = relay_service_kind()
    if kind == "launchd":
        stop = _run(["launchctl", "bootout", f"gui/{os.getuid()}/{RELAY_SERVICE_LABEL}"])
        path = _relay_launchd_path()
    elif kind == "systemd":
        stop = _run(["systemctl", "--user", "disable", "--now", RELAY_SERVICE_UNIT])
        path = _relay_systemd_path()
    else:
        return
    relay_audit(prov, operation, "stop_service", f"{kind}_exit_{stop.returncode}")
    try:
        os.remove(path)
    except OSError as e:
        relay_audit(prov, operation, "remove_service_registration", type(e).__name__)
    else:
        relay_audit(prov, operation, "remove_service_registration", "ok")
    if kind == "systemd":
        _run(["systemctl", "--user", "daemon-reload"])


def relay_serve_forever() -> int:
    """OS のサービス管理（launchd / systemd）から起動される中継の本体。

    mag.py が更新されたら自分から終了し、サービス管理に新しい版で起動し直してもらう。
    """
    path = os.path.realpath(__file__)

    def mtime():
        try:
            return os.stat(path).st_mtime
        except OSError:
            return None
    loaded = mtime()
    log(f"relay service: 開始 (pid {os.getpid()})")
    try:
        while True:
            relay_supervise()
            time.sleep(2)
            if mtime() != loaded:
                log("relay service: mag.py が更新されたので再起動します")
                return 0
    except KeyboardInterrupt:
        log(f"relay service: interrupted (pid {os.getpid()})")
        return 0
    except Exception as e:
        log(f"relay service: exited with {type(e).__name__} (pid {os.getpid()})")
        raise
    finally:
        for srv in list(_RELAY_SERVERS.values()):
            srv.stop()
        _RELAY_SERVERS.clear()
        tunnel_stop()


def relay_ensure_running(prov: str) -> str | None:
    """Start the existing relay implementation before changing client settings."""
    listening = relay_listening if prov == "claude" else codex_relay_listening
    if listening():
        return None
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    err = relay_service_start()
    if err:
        relay_audit(prov, "start relay service", "register_or_start_service", "failed")
        return err
    until = time.monotonic() + RELAY_START_WAIT
    while time.monotonic() < until:
        if listening(0.2):
            return None
        time.sleep(0.2)
    relay_audit(prov, "start relay service", "listener_health_check", "timeout")
    return T("relay did not start listening; see the relay logs",
             "中継が待ち受けを始めませんでした。relay のログを確認してください")


def relay_stop_if_unused(prov: str, operation: str) -> None:
    if (not relay_enabled() and not codex_relay_enabled() and not server_enabled()
            and not tunnel_command(remote_conf()) and relay_service_installed()):
        relay_service_stop(prov, operation)


def relay_rollback(prov: str, operation: str) -> None:
    apply = relay_settings_apply if prov == "claude" else codex_config_apply
    set_enabled = set_relay_enabled if prov == "claude" else set_codex_relay_enabled
    try:
        apply(False)
    except (RuntimeError, OSError) as e:
        relay_audit(prov, operation, "restore_client_settings", type(e).__name__)
    set_enabled(False)
    relay_audit(prov, operation, "disable", "rollback")
    relay_stop_if_unused(prov, operation)


@serialized_relay_change
def relay_prepare_switch(prov: str, *, operation: str = "account switch") -> bool:
    if prov not in ("claude", "codex"):
        return True                       # 中継があるのは Claude Code と Codex だけ
    enabled = relay_enabled if prov == "claude" else codex_relay_enabled
    installed = relay_settings_installed if prov == "claude" else codex_config_installed
    apply = relay_settings_apply if prov == "claude" else codex_config_apply
    set_enabled = set_relay_enabled if prov == "claude" else set_codex_relay_enabled
    if enabled() and not main_slug(prov) and not remote_conf():
        # An orphan flag must not make `use` report a switch it never applies.
        relay_audit(prov, operation, "verify_main_account", "missing")
        apply(False)
        set_enabled(False)
        relay_audit(prov, operation, "disable", "missing_main_account")
        reconcile_current()
    if not enabled():
        if installed():
            apply(False)
            reconcile_current()
        return True
    listening = relay_listening if prov == "claude" else codex_relay_listening
    if listening() and installed():
        return True
    enable = relay_turn_on if prov == "claude" else codex_relay_turn_on
    return enable(operation=f"{operation} repair") == 0


def relay_listening(timeout: float = 1.0) -> bool:
    return _relay_is_listening(relay_port(), "claude", timeout)


# ── Codex の中継（利用枠だけを予備へ回す） ──
# Codex は config.toml の openai_base_url で、会話（モデル一覧と responses）の行き先だけを
# 変えられる。そこを手元の平文 HTTP 中継に向け、中継が chatgpt.com へ TLS で送り直す。
# リモート操作・Cloud タスク・プラグインは別の道（/backend-api/wham など）で直接行くので、
# ログイン（auth.json）はメインのまま残る。証明書も環境変数も使わない。
CODEX_UPSTREAM = "chatgpt.com"
CODEX_RELAY_PREFIX = "/backend-api/codex"
CODEX_RELAY_MARK = "# added by magazine: Codex usage relay (`mag main clear codex` removes it)"
CODEX_RENEW_BEFORE = 2 * 86400.0   # サーバーが持つ Codex のログインを、期限のこれだけ前に更新する
CODEX_FAIL_HOLD = 600          # 予備が 401/403 を返したら、この秒数はメインのまま通す
CODEX_IDLE_CLOSE = 3.0         # 枠の持ち主が変わった接続は、この秒数無通信になったら閉じる


def codex_relay_port() -> int:
    return int(config().get("codex_relay_port") or 47822)


def codex_relay_url() -> str:
    return f"http://127.0.0.1:{codex_relay_port()}{CODEX_RELAY_PREFIX}"


def codex_relay_enabled() -> bool:
    return bool((state().get("relay_codex") or {}).get("enabled"))


def set_codex_relay_enabled(on: bool) -> None:
    with edit_state() as s:
        s.setdefault("relay_codex", {})["enabled"] = on


def codex_account_id(auth: dict | None) -> str | None:
    auth = auth or {}
    return (auth.get("tokens") or {}).get("account_id") or codex_identity(auth).get("account_id")


def codex_fresh_locked(slug: str, verify: bool = False) -> tuple[dict | None, str | None, bool]:
    """保管庫の認証を、プロセス間ロックの中で必要なら更新する。

    refresh token は使い捨てなので、中継（watch の中）と `mag use` が同時に
    同じ予備を更新すると、遅れた方が「失効」と誤判定する。ロックの中で
    保管庫を読み直してから更新する。
    """
    with file_lock(os.path.join(ROOT, "locks", f"codex-refresh-{slug}.lock")):
        auth = codex_stored_auth(slug)
        if not auth:
            return None, T("no stored credential", "認証情報がありません"), True
        return codex_ensure_fresh(slug, auth, verify=verify)


def codex_renew_locked(slug: str) -> tuple[bool, str | None]:
    """期限が近い保管庫の認証を更新する。(更新したか, 失効理由)。

    会話が来たときの更新（期限の 5 分前）だけでは、Codex を使わない間 refresh token が
    使われずに古くなり、使おうとしたときに初めて失効に気づく。アクセストークンの期限
    （2026-12 の実測で 10 日）の CODEX_RENEW_BEFORE 前に、会話を待たずに更新する。
    """
    with file_lock(os.path.join(ROOT, "locks", f"codex-refresh-{slug}.lock")):
        auth = codex_stored_auth(slug)
        tok = (auth or {}).get("tokens") or {}
        exp = jwt_claims(tok.get("access_token") or "").get("exp")
        if not tok.get("refresh_token") or not exp or exp - now() >= CODEX_RENEW_BEFORE:
            return False, None
        _auth, dead, checked = codex_ensure_fresh(slug, auth, verify=True)
        return bool(checked and not dead), dead


class CodexRelayAuth:
    """Codex の会話リクエストを、どのアカウントの認証で送るか決める。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._tokens = {}          # slug -> (access_token, account_id, 期限)
        self._main_id = (None, None, 0.0)   # (main slug, account id, 読んだ時刻)
        self._failed = {}          # slug -> この時刻まで使わない
        self._warned = {}
        self._own = OwnLogin(lambda: ((codex_live_auth() or {}).get("tokens") or {}).get("access_token"))

    def _is_live(self, token: str) -> bool:
        """届いた認証が auth.json のログイン（メイン）そのものか。

        アカウント番号だけでは、ログインを持たない別のプロセス（同じ Mac の別ユーザー
        を含む）が予備の枠を使えてしまう。メインのトークンを持っている者だけを通す。
        """
        return self._own.has(token)

    def main_account_id(self, main: str) -> str | None:
        with self._lock:
            slug, acc, at = self._main_id
        if slug == main and acc and now() - at < 60:
            return acc
        acc = codex_account_id(codex_stored_auth(main))
        with self._lock:
            self._main_id = (main, acc, now())
        return acc

    def paying(self) -> str | None:
        """いま枠を使わせたい予備の slug。メインのまま通すなら None。"""
        if not codex_relay_enabled():
            return None
        cur, main = get_current("codex"), main_slug("codex")
        if not cur or not main or cur == main:
            return None
        with self._lock:
            if self._failed.get(cur, 0) > now():
                return None
        return cur

    def token_for(self, slug: str) -> tuple[str, str] | None:
        with self._lock:
            hit = self._tokens.get(slug)
        if hit and hit[2] - now() > 120:
            return hit[0], hit[1]
        auth, dead, _checked = codex_fresh_locked(slug)
        tok = ((auth or {}).get("tokens") or {}).get("access_token")
        acc = codex_account_id(auth)
        exp = jwt_claims(tok or "").get("exp") or 0
        if dead or not tok or not acc or (exp and exp <= now()):
            return None
        with self._lock:
            self._tokens[slug] = (tok, acc, exp or now() + 300)
        return tok, acc

    def replacement(self, account_header: str | None, bearer: str | None) -> tuple[str, str, str] | None:
        """(slug, access token, account id)。差し替えないなら None。"""
        slug = self.paying()
        if not slug or not account_header or not bearer:
            return None
        main = main_slug("codex")
        if account_header != self.main_account_id(main) or not self._is_live(bearer):
            return None            # メインのログイン以外から来たものは触らない
        try:
            got = self.token_for(slug)
            err = None
        except Exception as e:
            got, err = None, e
        if not got:
            self._warn(slug, f"認証を用意できず ({err or 'no token'})")
            return None
        return slug, got[0], got[1]

    def mark_failed(self, slug: str, status: int) -> None:
        with self._lock:
            self._failed[slug] = now() + CODEX_FAIL_HOLD
            self._tokens.pop(slug, None)
        self._warn(slug, f"上流が {status} を返した")

    def _warn(self, slug: str, why: str) -> None:
        if now() - self._warned.get(slug, 0) < 3600:
            return
        self._warned[slug] = now()
        log(f"relay(codex): {slug} の{why}ため、メインの枠で送信します")
        notify("🔫 claude-magazine", f"Codex: {label_of(slug)} が使えないため、メインの枠で送信しています")


class CodexConn:
    """中継中の 1 本の接続。どのアカウントで送ったかと、最後に通信した時刻を持つ。"""

    def __init__(self, client, upstream):
        self.client, self.upstream = client, upstream
        self.slug = None           # None = メインのまま
        self.used = False          # /backend-api/codex/ のリクエストを通したか
        self.awaiting = False      # 差し替えたリクエストの応答待ち
        self.last = now()

    def close(self) -> None:
        _relay_close(self.client)
        _relay_close(self.upstream)


def codex_rewrite_head(head: bytes, auth: CodexRelayAuth, conn: CodexConn) -> tuple[bytes, dict, bool]:
    """Host を chatgpt.com に直し、会話のリクエストなら認証を予備のものに差し替える。"""
    lines = head.decode("latin-1").split("\r\n")
    path = (lines[0].split(" ") + ["", ""])[1]
    hdr = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            hdr[k.strip().lower()] = v.strip()
    swap = None
    if path.startswith(CODEX_RELAY_PREFIX + "/"):
        conn.used = True
        bearer = hdr.get("authorization", "")
        bearer = bearer[7:] if bearer.lower().startswith("bearer ") else None
        swap = auth.replacement(hdr.get("chatgpt-account-id"), bearer)
    for i, ln in enumerate(lines):
        if not i or ":" not in ln:
            continue
        key = ln.split(":", 1)[0].strip().lower()
        if key == "host":
            lines[i] = f"Host: {CODEX_UPSTREAM}"
        elif swap and key == "authorization":
            lines[i] = f"Authorization: Bearer {swap[1]}"
        elif swap and key == "chatgpt-account-id":
            lines[i] = f"ChatGPT-Account-Id: {swap[2]}"
    if conn.used:
        conn.slug = swap[0] if swap else None
        conn.awaiting = bool(swap)
    conn.last = now()
    return "\r\n".join(lines).encode("latin-1"), hdr, bool(swap)


def codex_back_pipe(upstream, client, conn: CodexConn, auth: CodexRelayAuth) -> None:
    """上流→Codex。中身は変えない。差し替えた直後の応答が 401/403 なら、その予備を外す。"""
    try:
        while True:
            data = upstream.recv(65536)
            if not data:
                break
            conn.last = now()
            if conn.awaiting and data.startswith(b"HTTP/1."):
                conn.awaiting = False
                try:
                    status = int(data[9:12])
                except ValueError:
                    status = 0
                if status in (401, 403) and conn.slug:
                    auth.mark_failed(conn.slug, status)
            client.sendall(data)
    except (OSError, ValueError):
        pass
    finally:
        for s in (upstream, client):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class CodexRelayServer(RelayServer):
    """平文 HTTP で受けて chatgpt.com へ TLS で送り直す（CONNECT は使わない）。"""

    def __init__(self, port: int, auth: CodexRelayAuth | None = None):
        super().__init__(port)
        self.auth = auth or CodexRelayAuth()
        self.conns = set()
        self._conns_lock = threading.Lock()

    def server_ctx(self):
        return None                # 証明書は使わない

    def start(self) -> None:
        super().start()
        threading.Thread(target=self._sweep_loop, name="mag-relay-codex-sweep", daemon=True).start()

    def _sweep_loop(self) -> None:
        while self.alive():
            time.sleep(1.0)
            self.sweep()

    def sweep(self) -> None:
        """枠の持ち主が変わったら、前の持ち主で張った接続を、静かになった時点で閉じる。

        Codex は会話を WebSocket 1 本で続けるので、閉じないと切り替えが効かない。
        閉じれば Codex が張り直し、その時点の持ち主で送り直す。
        """
        want = self.auth.paying()
        with self._conns_lock:
            stale = [c for c in self.conns
                     if c.used and c.slug != want and now() - c.last >= CODEX_IDLE_CLOSE]
        for c in stale:
            log(f"relay(codex): 枠の持ち主が変わったので接続を張り直させます（{c.slug or 'main'} → {want or 'main'}）")
            c.close()

    def connect_upstream(self):
        raw = socket.create_connection((CODEX_UPSTREAM, 443), timeout=30)
        try:
            ctx = ssl.create_default_context()
            ctx.set_alpn_protocols(["http/1.1"])
            return ctx.wrap_socket(raw, server_hostname=CODEX_UPSTREAM)
        except Exception:
            raw.close()
            raise

    def _handle(self, client, addr) -> None:
        upstream = conn = None
        try:
            client.settimeout(30)
            head, rest = _recv_head(client, b"")
            if not head or _relay_health_reply(client, head, "codex"):
                return
            if remote_conf():
                client.settimeout(None)
                remote_relay_loop(client, head + rest, "codex", self.auth._is_live, self.connect_upstream)
                return
            try:
                upstream = self.connect_upstream()
            except (OSError, ssl.SSLError):
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            client.settimeout(None)
            upstream.settimeout(None)
            conn = CodexConn(client, upstream)
            with self._conns_lock:
                self.conns.add(conn)
            back = threading.Thread(target=codex_back_pipe, args=(upstream, client, conn, self.auth), daemon=True)
            back.start()
            relay_forward_requests(client, upstream, self.auth, buf=head + rest,
                                   rewrite=lambda head: codex_rewrite_head(head, self.auth, conn))
            back.join(30)
        except (OSError, EOFError, ValueError, ssl.SSLError):
            pass
        except Exception as e:
            log(f"relay(codex): 接続処理エラー: {type(e).__name__}: {e}")
        finally:
            if conn:
                with self._conns_lock:
                    self.conns.discard(conn)
            _relay_close(client)
            _relay_close(upstream)


def codex_relay_listening(timeout: float = 1.0) -> bool:
    return _relay_is_listening(codex_relay_port(), "codex", timeout)


# ── Codex の設定（config.toml の openai_base_url） ──
def codex_config_path() -> str:
    return os.path.join(os.path.dirname(CODEX_AUTH_PATH), "config.toml")


def _codex_top_level_lines(text: str) -> list:
    """最初のテーブル見出し（[...]）より前の行。TOML の最上位キーはここにしか書けない。"""
    out = []
    for ln in text.splitlines():
        if ln.lstrip().startswith("["):
            break
        out.append(ln)
    return out


def codex_config_conflict() -> str | None:
    """自分以外が openai_base_url を設定していれば、その内容。"""
    path = codex_config_path()
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = ""
    for ln in _codex_top_level_lines(text):
        if re.match(r"\s*openai_base_url\s*=", ln) and codex_relay_url() not in ln:
            return f"{path}: {ln.strip()}"
    if os.environ.get("OPENAI_BASE_URL"):
        return "OPENAI_BASE_URL"
    return None


def codex_config_installed() -> bool:
    try:
        with open(codex_config_path(), encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return False
    return any(re.match(r"\s*openai_base_url\s*=", ln) and codex_relay_url() in ln
               for ln in _codex_top_level_lines(text))


def codex_config_apply(enable: bool) -> None:
    """config.toml の先頭に 1 行足す／自分が足した行だけ消す（元はバックアップ）。"""
    path = codex_config_path()
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = None
    lines = (text or "").splitlines(keepends=True)
    ours = re.compile(r"\s*openai_base_url\s*=\s*\"http://127\.0\.0\.1:\d+" + re.escape(CODEX_RELAY_PREFIX) + r"\"")
    kept = [ln for ln in lines if ln.strip() != CODEX_RELAY_MARK and not ours.match(ln)]
    if enable:
        new = [CODEX_RELAY_MARK + "\n", f'openai_base_url = "{codex_relay_url()}"\n'] + kept
    else:
        new = kept
    if new == lines:
        return
    if text is not None:
        backup = path + f".bak.{time.time_ns()}"
        shutil.copy2(path, backup)
        print(T(f"backup: {backup}", f"バックアップ: {backup}"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".mag.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("".join(new))
    if text is not None:
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def codex_install_main_login() -> str | None:
    """auth.json（Codex のログイン）をメインにする。失敗理由を返す。"""
    main = main_slug("codex")
    if not main:
        return T("no main account", "メインアカウントが未設定です")
    with codex_auth_lock():
        codex_sync_live()
        live_id = codex_account_id(codex_live_auth())
        if live_id and live_id == codex_account_id(codex_stored_auth(main)):
            return None
        auth, dead, checked = codex_fresh_locked(main, verify=True)
        if dead or not auth:
            return dead or T("no stored credential", "認証情報がありません")
        if not checked:
            return T("could not confirm the credential is valid (network error)",
                     "認証情報が有効か確認できません（ネットワークエラー）")
        try:
            codex_install_auth(auth)
        except (RuntimeError, OSError) as e:
            return str(e)
    log(f"relay(codex): ログインをメイン {main} にしました")
    codex_apply_selection()          # 共有サーバーにも、再起動なしでメインを渡す
    return None


@serialized_relay_change
def codex_relay_turn_on(*, operation: str = "mag relay on") -> int:
    """Codex の中継を ON にする（何度呼んでもよい）。`mag main` からも呼ばれる。"""
    if IS_WINDOWS:
        print(T("✗ the Codex relay is not supported on Windows yet", "✗ Codex の中継は Windows ではまだ使えません"),
              file=sys.stderr)
        return 1
    main = main_slug("codex")
    rem = remote_conf()
    if rem and not ((codex_live_auth() or {}).get("tokens") or {}).get("access_token"):
        print(T("✗ sign in to Codex on this machine first: `codex login`",
                "✗ 先にこの PC の Codex でログインしてください: `codex login`"), file=sys.stderr)
        return 1
    if not main and not rem:
        print(T("✗ choose the main Codex account first: `mag main ALIAS`",
                "✗ 先に Codex のメインアカウントを決めてください: `mag main ALIAS`"), file=sys.stderr)
        return 1
    if conflict := codex_config_conflict():
        print(T(f"✗ Codex already has its own server address ({conflict}); the relay cannot replace it",
                f"✗ Codex に別の接続先が設定済みです（{conflict}）。中継はこれと併用できません"), file=sys.stderr)
        return 1
    set_codex_relay_enabled(True)       # 先に立てる: ログインを入れ替えても「使う枠」は動かさない
    step = "service_start"
    try:
        err = relay_ensure_running("codex")
        if err:
            raise RuntimeError(err)
        step = "main_login"
        err = None if rem else codex_install_main_login()
        if err:
            raise RuntimeError(err)
        step = "apply_client_settings"
        codex_config_apply(True)
    except (RuntimeError, OSError) as e:
        relay_audit("codex", operation, step, type(e).__name__)
        relay_rollback("codex", operation)
        reconcile_current()
        print(T(f"✗ could not enable Codex relay: {e}", f"✗ Codex の中継を有効にできません: {e}"), file=sys.stderr)
        return 1
    if rem:
        print(T(f"✓ Codex relay on: Codex stays signed in on this machine; conversations use the accounts on {rem['url']}",
                f"✓ Codex の中継 ON: Codex のログインはこの PC のまま、会話は {rem['url']} のアカウントの枠で送ります"))
        print(T("  Restart Codex (the app, open sessions and its background server) to use it.",
                "  Codex（アプリ・開いているセッション・常駐サーバー）を再起動すると使われます。"))
        return 0
    print(T(f"✓ Codex relay on: Codex stays signed in to {describe(find_account(main))};"
            f" usage is charged to {label_of(get_current('codex'))}",
            f"✓ Codex の中継 ON: Codex のログインは {describe(find_account(main))} のまま、"
            f"利用枠は {label_of(get_current('codex'))} から使います"))
    print(T("  Remote control, Cloud tasks and plugins stay on the main account.",
            "  リモート操作・Cloud タスク・プラグインはメインに残ります。"))
    print(T("  Relay is running (restarts automatically).", "  中継は稼働中です（停止時は自動再起動）。"))
    print(T("  Restart Codex (the app, open sessions and its background server) to use the relay;"
            " until then they keep using the main account's usage.",
            "  Codex（アプリ・開いているセッション・常駐サーバー）を再起動すると中継を使います。"
            "それまではメインの枠を使います。"))
    return 0


@serialized_relay_change
def codex_relay_turn_off(*, operation: str = "mag relay off") -> int:
    if not codex_relay_enabled() and not codex_config_installed():
        print(T("Codex relay is already off", "Codex の中継はすでに OFF です"))
        return 0
    try:
        codex_config_apply(False)
    except OSError as e:
        relay_audit("codex", operation, "restore_client_settings", type(e).__name__)
        print(T(f"✗ could not update the Codex settings: {e}", f"✗ Codex の設定を更新できません: {e}"), file=sys.stderr)
        return 1
    set_codex_relay_enabled(False)
    relay_audit("codex", operation, "disable", "ok")
    relay_stop_if_unused("codex", operation)
    main = main_slug("codex")
    if main:
        set_current("codex", main)      # ログイン＝メインが、そのまま使う枠になる
    print(T("✓ Codex relay off. Restart Codex so it stops using the relay.",
            "✓ Codex の中継 OFF。Codex を再起動してください。"))
    return 0


# ── Claude Code の設定（settings.json の env） ──
def _claude_settings_path() -> str:
    return os.path.join(claude_config_dir(), "settings.json")


def relay_env_values(existing_env: dict) -> dict:
    """settings.json の env に入れる値。既存の NO_PROXY・追加 CA は残して足す。"""
    no_proxy = [p.strip() for p in str(existing_env.get("NO_PROXY") or os.environ.get("NO_PROXY") or "").split(",")
                if p.strip()]
    for h in RELAY_NO_PROXY:
        if h not in no_proxy:
            no_proxy.append(h)
    ca = relay_ca_path()
    prev_ca = existing_env.get("NODE_EXTRA_CA_CERTS") or os.environ.get("NODE_EXTRA_CA_CERTS")
    if prev_ca and os.path.abspath(prev_ca) not in (ca, os.path.join(RELAY_DIR, "ca-bundle.pem")):
        # 会社の CA などを既に足している場合は、それと合わせた束を作る
        bundle = os.path.join(RELAY_DIR, "ca-bundle.pem")
        with open(prev_ca, encoding="utf-8") as a, open(ca, encoding="utf-8") as b, \
                open(bundle, "w", encoding="utf-8") as out:
            out.write(a.read().rstrip() + "\n" + b.read())
        ca = bundle
    return {"HTTPS_PROXY": relay_url(), "NODE_EXTRA_CA_CERTS": ca, "NO_PROXY": ",".join(no_proxy)}


def relay_settings_conflict() -> str | None:
    """他の HTTPS プロキシが既に使われているなら、その説明を返す。"""
    settings = read_json(_claude_settings_path(), {}) if os.path.exists(_claude_settings_path()) else {}
    env = (settings or {}).get("env") or {}
    for where, src in (("settings.json", env), ("shell", os.environ)):
        for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            val = src.get(key)
            if val and val != relay_url():
                return f"{key}={val} ({where})"
    return None


def relay_settings_apply(enable: bool) -> None:
    path = _claude_settings_path()
    settings = read_json(path, None) if os.path.exists(path) else {}
    if not isinstance(settings, dict):
        raise RuntimeError(T(f"{path} must contain a JSON object", f"{path} は JSON オブジェクトである必要があります"))
    env = dict(settings.get("env") or {})
    rs = relay_state()
    if enable:
        new = relay_env_values(env)
        # 2 回目以降の on では、最初に控えた「元の値」を残す（中継の値で上書きしない）
        saved = (rs.get("saved_env") if relay_settings_installed() and rs.get("saved_env") is not None
                 else {k: env.get(k) for k in new})
        changed = any(env.get(k) != v for k, v in new.items())
        env.update(new)
    else:
        saved = rs.get("saved_env") or {}
        ours = {"HTTPS_PROXY": relay_url()}
        changed = False
        for k in ("HTTPS_PROXY", "NODE_EXTRA_CA_CERTS", "NO_PROXY"):
            if k not in env:
                continue
            if k == "HTTPS_PROXY" and env[k] != ours[k]:
                continue      # 自分が入れた値でなければ触らない
            if k == "NODE_EXTRA_CA_CERTS" and not str(env[k]).startswith(RELAY_DIR):
                continue
            if saved.get(k) is None:
                env.pop(k)
            else:
                env[k] = saved[k]
            changed = True
    if not changed:
        if enable:
            with edit_state() as s:
                s.setdefault("relay", {}).setdefault("saved_env", saved)
        return
    if os.path.exists(path):
        backup = path + f".bak.{time.time_ns()}"
        shutil.copy2(path, backup)
        print(T(f"backup: {backup}", f"バックアップ: {backup}"))
    if env:
        settings["env"] = env
    else:
        settings.pop("env", None)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_json(path, settings)
    with edit_state() as s:
        r = s.setdefault("relay", {})
        if enable:
            r["saved_env"] = saved
        else:
            r.pop("saved_env", None)


def relay_settings_installed() -> bool:
    settings = read_json(_claude_settings_path(), {}) if os.path.exists(_claude_settings_path()) else {}
    env = (settings or {}).get("env") or {}
    return env.get("HTTPS_PROXY") == relay_url() and str(env.get("NODE_EXTRA_CA_CERTS") or "").startswith(RELAY_DIR)


def set_relay_enabled(on: bool) -> None:
    with edit_state() as s:
        s.setdefault("relay", {})["enabled"] = on


def install_main_login() -> str | None:
    """Keychain（本体のログイン）をメインにする。失敗理由を返す。"""
    main = main_slug("claude")
    if not main:
        return T("no main account", "メインアカウントが未設定です")
    sync_live_credentials()
    live_rt = (current_oauth() or {}).get("refreshToken")
    stored = stored_oauth(main)
    if not stored:
        return T("no stored credential in keychain", "Keychain に認証情報がありません")
    if live_rt and live_rt == stored.get("refreshToken"):
        return None
    try:
        install_oauth(ensure_fresh(main, stored))
    except RuntimeError as e:
        return str(e)
    log(f"relay: 本体のログインをメイン {main} にしました")
    return None


# ── magazine server（複数の PC から同じアカウント群を使うための司令塔） ───────────
# サーバーが全アカウントの認証を持ち、会話リクエストを 1 件ずつ「どのアカウントの枠で
# 送るか」決めて上流へ送る。クライアント側の PC は、これまでの中継（relay）がそのまま
# 窓口になる: ログイン（Artifact・Remote Control など）はその PC のまま、会話だけを
# 鍵付きでサーバーへ回す。サーバーに届かないときは、その PC のログインの枠でそのまま送る。
#
# 認証情報の持ち主はサーバーだけにする。Anthropic / OpenAI の refresh token は使い捨てで、
# 同じログインを 2 台が更新すると片方が失効するため、クライアントへは渡さない
# （Google のログインを保存先ごと差し替える Antigravity だけは例外で、起動時に渡す）。
SERVER_SERVICE = "claude-magazine-server"      # 鍵の保管名（サーバー側 "server" / クライアント側 "client"）
SERVER_PREFIX = "/_magazine"
SERVER_DEFAULT_PORT = 47830
SERVER_TUNNEL_PORT = 47831                     # ssh:// で繋ぐとき、この PC 側に開くポート
SERVER_BODY_LIMIT = 256 * 1024 * 1024
SERVER_IO = 900.0                              # 通信が止まったとみなす秒数
SERVER_CLI_TIMEOUT = 180.0
# クライアントからそのまま実行できるコマンド（台帳と枠の操作だけ）
REMOTE_FORWARD = ("remove", "rm", "rename", "mv", "status", "st", "list", "ls", "limits", "l",
                  "load", "use", "next", "hit")
SERVER_CLI = REMOTE_FORWARD + ("_register",)
ORCH_USAGE_PATH = os.path.join(ROOT, "server-usage.json")
ORCH_POOLS_PATH = os.path.join(ROOT, "server-pools.json")     # 会話から覚えたモデル別の枠（名前 → 測るときのモデル）
ORCH_POOL_RELEARN = 3600.0      # 同じモデルのまま User-Agent だけが変わったとき、書き直すまでの間隔
ORCH_VIEW_TTL = 1.0
ORCH_HOLD_AUTH = 600.0         # 401/403 を返したアカウントを外しておく秒数
ORCH_HOLD_UNKNOWN = 300.0      # 429 で復帰時刻が分からないとき
# 外したアカウントの記録は、Anthropic 側で変わっても（プランの変更、枠の前倒しの戻り）サーバーは知らない。
# 外しているアカウントは周回ごと（約 5 分）に測り直し、送れる先が無いときはその場で測り直す。
ORCH_RELOOK_AGE = 60.0         # 送れる先が無いとき、これより古い記録は測り直す
ORCH_RELOOK_EVERY = 120.0      # 同じアカウントをその場で測り直す間隔（上限が続く間、会話ごとに測らない）
ORCH_RELOOK_WAIT = 20.0        # その場で測り直すのを待つ秒数
ORCH_RELEASE_AFTER = 300.0     # 上限を記録してからこの間は、測り直しで戻さない（使用量 API の反映の遅れ）
ORCH_RL_PREFIX = "anthropic-ratelimit-unified-"
REMOTE_DOWN_HOLD = 30.0        # 待っても届かなかった直後、試さずに直接送る秒数
# サーバーが一時的に応答しないとき、直接送る前に待って送り直す間隔。計 15 秒。サーバーの再起動
# （約 3 秒）のあと、前に置いた Cloudflare Tunnel が繋がり直すまで 502 が続く。計 6 秒では足りなかった（2026-12-09）
REMOTE_RETRY_WAITS = (1.0, 2.0, 3.0, 4.0, 5.0)
REMOTE_GATEWAY_DOWN = (502, 503, 504, 520, 521, 522, 523, 524, 530)   # 途中の機器が「サーバーが応答しない」と返す状態


def server_conf() -> dict:
    return state().get("server") or {}


def server_enabled() -> bool:
    """この PC が magazine server として動く設定か。"""
    return bool(server_conf().get("enabled"))


def server_addr() -> tuple[str, int]:
    c = server_conf()
    return str(c.get("bind") or "127.0.0.1"), int(c.get("port") or SERVER_DEFAULT_PORT)


def server_key() -> str | None:
    return (kc_read(SERVER_SERVICE, "server") or {}).get("key")


USE_KEY_PREFIX = "mgu_"
USE_KEY_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


def server_use_keys() -> dict:
    """会話を送ることだけができる鍵。{名前: {"key", "created_at"}}。

    サーバーの鍵（mgz_…）はアカウントの追加・削除もできる。CI のように、他人の書いた
    コードやプロンプトが動く場所へ置く鍵は、漏れても枠を使われるだけで済むものにする。
    名前ごとに作るので、1 つを取り消しても接続中の PC やほかの利用先には影響しない。
    """
    saved = kc_read(SERVER_SERVICE, "use-keys")
    return {n: v for n, v in saved.items() if isinstance(v, dict) and v.get("key")} if isinstance(saved, dict) else {}


def remote_conf() -> dict | None:
    """接続先の magazine server の設定。繋いでいなければ None。"""
    if os.environ.get("MAGAZINE_SERVER_EXEC"):
        return None            # サーバーが自分の中で実行しているコマンドは、手元の台帳を見る
    r = state().get("remote") or {}
    return r if r.get("url") else None


# ── HTTP/1.1 を 1 件ずつ扱う小物（サーバーとクライアント側の中継で共用） ──
def http_parse_head(head: bytes) -> tuple[str, str, dict, list]:
    """(最初の語, 2 番目の語, 小文字ヘッダー辞書, 行)。リクエストなら (メソッド, パス, …)。"""
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ", 2)
    hdr = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            hdr[k.strip().lower()] = v.strip()
    return parts[0], (parts[1] if len(parts) > 1 else ""), hdr, lines


# 上流へ送る前に落とすヘッダー（名前の先頭一致）。自分用の x-magazine-* に加えて、
# 手前のリバースプロキシ（Cloudflare Tunnel など）が足すもの。cf-* や cdn-loop が残ると、
# 同じく Cloudflare の後ろにいる上流（chatgpt.com）がループと見なして 403 を返す。
SERVER_DROP_HEADERS = ("x-magazine-", "cf-", "cdn-loop", "x-forwarded-", "x-real-ip", "true-client-ip")


def http_rewrite_head(first: str, lines: list, replace: dict, drop: tuple = ()) -> bytes:
    """頭を組み直す。replace は {小文字のヘッダー名: 行全体}。

    並び順は元のまま保ち、無かったものは末尾に足す。値が None の名前と、
    drop のどれかで始まる名前は落とす。
    """
    out, seen = [first], set()
    for ln in lines[1:]:
        if not ln or ":" not in ln:
            continue
        key = ln.split(":", 1)[0].strip().lower()
        if key in replace:
            if key not in seen and replace[key] is not None:
                out.append(replace[key])
            seen.add(key)
        elif not (drop and key.startswith(drop)):
            out.append(ln)
    out += [v for k, v in replace.items() if k not in seen and v is not None]
    return ("\r\n".join(out) + "\r\n\r\n").encode("latin-1")


def http_read_body(sock, buf: bytes, hdr: dict, limit: int = SERVER_BODY_LIMIT) -> tuple[bytes, bytes]:
    """本文を最後まで読む（chunked は解いて返す）。返り値: (本文, 読み過ぎた分)。"""
    if "chunked" in hdr.get("transfer-encoding", "").lower():
        body = bytearray()

        def line():
            nonlocal buf
            while b"\r\n" not in buf:
                data = sock.recv(65536)
                if not data:
                    raise EOFError
                buf += data
            ln, buf = buf.split(b"\r\n", 1)
            return ln

        while True:
            size = int(line().split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while line():           # トレーラーを空行まで
                    pass
                return bytes(body), buf
            if len(body) + size > limit:
                raise ValueError("body too large")
            while len(buf) < size + 2:
                data = sock.recv(65536)
                if not data:
                    raise EOFError
                buf += data
            body += buf[:size]
            buf = buf[size + 2:]
    n = int(hdr.get("content-length") or 0)
    if n > limit:
        raise ValueError("body too large")
    if len(buf) >= n:
        return buf[:n], buf[n:]
    acc = bytearray(buf)
    while len(acc) < n:
        data = sock.recv(min(1 << 20, n - len(acc)))
        if not data:
            raise EOFError
        acc += data
    return bytes(acc), b""


def http_read_response(sock, buf: bytes = b"") -> tuple[bytes, int, dict, bytes]:
    """応答の頭を読む（100 Continue などの途中経過は読み飛ばす）。(頭, 状態, ヘッダー, 残り)"""
    while True:
        head, buf = _recv_head(sock, buf)
        if head is None:
            raise EOFError("connection closed before a response")
        _version, code, hdr, _lines = http_parse_head(head)
        status = int(code) if code.isdigit() else 0
        if status == 101 or not 100 <= status < 200:
            return head, status, hdr, buf


def http_relay_body(src, dst, buf: bytes, method: str, status: int, hdr: dict) -> tuple[bool, bool, bytes]:
    """応答の本文を dst へ流す。返り値: (上流の接続を次も使えるか, 長さが分かる応答だったか, 残り)。

    長さの分からない応答は上流が閉じるまで流す。受け手にも終わりを伝える方法が
    接続を閉じることしか無いので、呼び出し側は受け手の接続も閉じること。
    """
    reuse = "close" not in hdr.get("connection", "").lower()
    if method == "HEAD" or status in (204, 304) or status < 200:
        return reuse, True, buf
    if "chunked" in hdr.get("transfer-encoding", "").lower():
        return reuse, True, _send_body_chunked(src, dst, buf)
    if hdr.get("content-length") is not None:
        return reuse, True, _send_body_exact(src, dst, buf, int(hdr["content-length"]))
    if buf:
        dst.sendall(buf)
    while True:
        data = src.recv(65536)
        if not data:
            return False, False, b""
        dst.sendall(data)


def http_strip_headers(head: bytes, prefix: str) -> bytes:
    lines = head.decode("latin-1").split("\r\n")
    return http_rewrite_head(lines[0], lines, {}, drop=(prefix,))


def http_reply(sock, status: int, payload: dict, extra: tuple = (), close: bool = False) -> None:
    """magazine server 自身の返事（上流の応答ではないもの）。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
              429: "Too Many Requests", 503: "Service Unavailable"}.get(status, "Error")
    head = [f"HTTP/1.1 {status} {reason}", "Content-Type: application/json; charset=utf-8",
            f"Content-Length: {len(body)}", f"X-Magazine-Server: {VERSION}", *extra]
    if close:
        head.append("Connection: close")
    sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)


class _Sink:
    """読み捨て用の送り先。"""

    def sendall(self, data) -> None:
        pass


class Upstreams:
    """1 本のクライアント接続が使う上流への接続（宛先ごとに 1 本を使い回す）。"""

    def __init__(self):
        self.socks = {}

    def drop(self, key) -> None:
        _relay_close(self.socks.pop(key, None))

    def close(self) -> None:
        for key in list(self.socks):
            self.drop(key)


def http_exchange(ups: Upstreams, key, connect, head: bytes, body: bytes) -> tuple:
    """リクエストを送り、応答の頭まで読む。(接続, 頭, 状態, ヘッダー, 残り)

    使い回した接続は、相手が黙って閉じていることがある。その場合だけ張り直して
    1 回送り直す（張ったばかりの接続で失敗したら、そのまま呼び出し側へ伝える）。
    """
    while True:
        sock = ups.socks.get(key)
        reused = sock is not None
        try:
            if sock is None:
                sock = ups.socks[key] = connect()
            sock.sendall(head)
            if body:
                sock.sendall(body)
            return (sock, *http_read_response(sock))
        except (OSError, EOFError, ValueError):
            ups.drop(key)
            if not reused:
                raise


_TLS_CTX = []


def tls_wrap(raw, host: str):
    if not _TLS_CTX:
        ctx = ssl.create_default_context()
        ctx.set_alpn_protocols(["http/1.1"])
        _TLS_CTX.append(ctx)
    try:
        sock = _TLS_CTX[0].wrap_socket(raw, server_hostname=host)
    except Exception:
        raw.close()
        raise
    sock.settimeout(SERVER_IO)
    return sock


def server_connect_upstream(prov: str):
    """上流（Anthropic / ChatGPT）へ繋ぐ。"""
    host = RELAY_HOST if prov == "claude" else CODEX_UPSTREAM
    return tls_wrap(socket.create_connection((host, 443), timeout=30), host)


def body_model(body: bytes) -> str | None:
    """会話リクエストの本文から、最上位の model を取り出す。"""
    m = re.match(rb'\s*\{\s*"model"\s*:\s*"([^"\\]+)"', body)
    if m:
        return m.group(1).decode("utf-8", "replace")
    try:
        model = json.loads(body).get("model")
    except (ValueError, AttributeError):
        return None
    return model if isinstance(model, str) else None


# ── どのアカウントの枠で送るか ──
def _future(ts) -> float | None:
    """まだ来ていない時刻だけを返す（過ぎた時刻・0・不明は None）。"""
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return None
    return ts if ts > now() else None


def _when(v) -> float | None:
    """ヘッダーの時刻（epoch 秒か ISO 8601）を epoch 秒にする。"""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return parse_iso(str(v))


def _spent(blk: dict | None, th: float) -> bool:
    """この枠が th% 以上使われているか。更新時刻を過ぎた記録は、もう前の枠の数字なので数えない。"""
    blk = blk or {}
    pct = blk.get("pct")
    if not isinstance(pct, (int, float)) or pct < th:
        return False
    ra = blk.get("resets_at")
    try:
        return not ra or float(ra) > now()
    except (TypeError, ValueError):
        return True


class Orchestrator:
    """会話リクエストごとに、枠を使うアカウントを決める。

    - 使えるアカウントのうち、週次の枠の更新（リセット）が近いものから使う。
      更新されると使い残しは消えるので、先に消える枠から使い切る。
    - モデル別の週次枠（usage API が "Fable" などの名前で返すもの）は、全体の枠とは別に
      数える。そのモデルの会話は、その枠が残っているアカウントの中から同じ規則で選ぶ。
    - `mag use` で選んだアカウントは、使い切るまで最優先にする。
    - 上流が 429 / 401 を返したアカウントは外し、同じリクエストを次のアカウントで送り直す。
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._view = (0.0, None)
        saved = read_json(ORCH_USAGE_PATH, {})
        self._usage = dict(saved) if isinstance(saved, dict) else {}   # slug -> 残量
        self._hold = {}            # (slug, 枠の名前) -> この時刻まで使わない
        self._hold_why = {}
        self._held_at = {}         # (slug, 枠の名前) -> 外した時刻
        self._paying = {}          # (provider, 枠の名前) -> 最後に選んだ slug
        self._used = {}            # slug -> 最後に選んだ時刻
        self._recorded = {}        # slug -> state へ残量を書いた時刻
        self._asked = {}           # slug -> 残量を取りに行った時刻
        self._renew_failed = {}    # slug -> Codex のログインの更新に失敗した時刻
        self._renew_now = set()    # 期限の前に断られた（401）・残量を読めない Codex のアカウント。次の周回で更新する
        self._renewed_at = {}      # slug -> 401 を受けて更新した時刻
        self._polled = 0.0
        self._claude_auth = RelayAuth()
        self._codex_auth = CodexRelayAuth()
        self.reprobe = set()       # すぐ残量を取り直したいアカウント
        self._force = set()        # 最近読めていても測り直すアカウント（新しい枠を覚えた直後）
        self._pools = known_pools()
        self.wake = threading.Event()

    # ── 台帳と残量 ──
    def view(self) -> dict:
        with self._lock:
            at, v = self._view
            if v is None or now() - at > ORCH_VIEW_TTL:
                v = {"accounts": accounts(), "state": state(), "config": config()}
                self._view = (now(), v)
            return v

    def invalidate(self) -> None:
        with self._lock:
            self._view = (0.0, None)

    def label(self, slug: str) -> str:
        return display(next((a for a in self.view()["accounts"] if a["slug"] == slug), None) or {"slug": slug})

    def usage_of(self, slug: str, st: dict) -> dict:
        mine = self._usage.get(slug) or {}
        seen = (st.get("limits") or {}).get(slug) or {}
        if "seven_day" not in mine and seen.get("windows") and (seen.get("ts") or 0) >= (mine.get("ts") or 0):
            return seen            # Codex / Antigravity は、最後に観測した枠の一覧を使う
        return mine

    def pool_of(self, prov: str, model: str | None) -> str:
        """このモデルが属する、モデル別の枠の名前。無ければ ""（全体の枠だけ）。"""
        if prov != "claude" or not model:
            return ""
        wanted = model.lower()
        names = {sc.get("model") for u in list(self._usage.values()) for sc in (u.get("scoped") or [])
                 if isinstance(sc, dict) and sc.get("model")} | set(self._pools)
        for name in sorted(names, key=len, reverse=True):
            if name.lower().replace(" ", "-") in wanted:
                return name
        return ""

    def usable(self, prov: str, slug: str, pool: str, model: str | None, v: dict) -> tuple[bool, float | None, str]:
        """(使えるか, 順番を決める更新時刻, 理由)。"""
        st, cfg = v["state"], v["config"]
        if cooldown_left(slug, st) > 0:
            return False, None, "cooldown"
        with self._lock:
            held = max(self._hold.get((slug, ""), 0.0), self._hold.get((slug, pool), 0.0))
        if held > now():
            return False, None, "held"
        u = self.usage_of(slug, st)
        if u.get("dead"):
            return False, None, "needs re-login"
        pinned = (st.get("manual_selection") or {}).get(prov) == slug
        if prov == "claude":
            # 従量課金が有効なアカウントは、枠を超えると黙って課金が始まる。手前で離れる。
            # 無効と分かっているアカウントは 429 で止まるだけなので、ほぼ使い切る
            # （429 を受けたら、そのリクエストを次のアカウントで送り直す）。
            metered_off = (u.get("metered") or {}).get("enabled") is False
            th = 100.0 if pinned else float(cfg["seven_day_threshold"] if metered_off else cfg["hotswap_threshold"])
            for k in ("five_hour", "seven_day"):
                if _spent(u.get(k), th):
                    return False, None, f"{WINDOW_LABEL[k]} {(u[k] or {}).get('pct'):.0f}%"
            reset = _future((u.get("seven_day") or {}).get("resets_at"))
            if pool:
                sc = next((x for x in u.get("scoped") or [] if x.get("model") == pool), None)
                if sc:
                    if _spent(sc, th):
                        return False, None, f"7d/{pool} {sc.get('pct'):.0f}%"
                    reset = _future(sc.get("resets_at")) or reset
            return True, reset, "ok"
        th = 100.0 if pinned else float(cfg["hotswap_threshold"])
        wins = [w for w in u.get("windows") or [] if isinstance(w, dict)]
        if prov == "antigravity" and model:
            wins = agy_relevant_windows(wins, model)
        for w in wins:
            if _spent(w, th):
                return False, None, f"{w.get('label')} {w.get('pct'):.0f}%"
        weekly = [w for w in wins if w.get("kind") == "seven_day" or (w.get("window_minutes") or 0) >= 10080]
        resets = [r for r in (_future(w.get("resets_at")) for w in (weekly or wins)) if r]
        return True, ((min(resets) if weekly else max(resets)) if resets else None), "ok"

    def candidates(self, prov: str, model: str | None = None, exclude=()) -> list:
        """使えるアカウントを、使う順に並べた slug の一覧。"""
        v = self.view()
        pool = self.pool_of(prov, model)
        pin = (v["state"].get("manual_selection") or {}).get(prov)
        rows = []
        for i, a in enumerate(a for a in v["accounts"] if provider_of(a) == prov):
            slug = a["slug"]
            if slug in exclude:
                continue
            ok, reset, _why = self.usable(prov, slug, pool, model, v)
            if ok:
                # 手動で選んだもの → 更新が近いもの → まだ枠が始まっていないもの（待っても減らない）
                rows.append((0 if slug == pin else 1, reset if reset else float("inf"), i, slug))
        return [r[-1] for r in sorted(rows)]

    def next_free(self, prov: str, model: str | None = None) -> tuple[str, float | None] | None:
        """使えるアカウントが無いとき、上限で外しているアカウントのうち、いちばん早く戻るもの。

        (slug, 戻る時刻)。時刻が分からなければ None を入れる。上限で外しているアカウントが
        1 つも無い（再ログイン待ちだけ、登録が無い）ときは None。
        """
        v = self.view()
        st, cfg = v["state"], v["config"]
        pool = self.pool_of(prov, model)
        pin = (st.get("manual_selection") or {}).get(prov)
        best = None
        for a in v["accounts"]:
            if provider_of(a) != prov:
                continue
            slug = a["slug"]
            u = self.usage_of(slug, st)
            if u.get("dead"):
                continue
            ends = []
            cd = ((st.get("cooldowns") or {}).get(slug) or {}).get("until")
            if _future(cd):
                ends.append(float(cd))
            with self._lock:
                for key in ((slug, ""), (slug, pool)):
                    if self._hold.get(key, 0.0) > now():
                        if self._hold_why.get(key) != "429":
                            ends = None        # 認証の問題で外している。上限ではない
                            break
                        ends.append(self._hold[key])
            if ends is None:
                continue
            th = 100.0 if slug == pin else float(cfg["seven_day_threshold"] if prov == "claude" and
                                                  (u.get("metered") or {}).get("enabled") is False
                                                  else cfg["hotswap_threshold"])
            if prov == "claude":
                wins = [u.get("five_hour"), u.get("seven_day")]
                wins += [x for x in u.get("scoped") or [] if pool and x.get("model") == pool]
            else:
                wins = [w for w in u.get("windows") or [] if isinstance(w, dict)]
                if prov == "antigravity" and model:
                    wins = agy_relevant_windows(wins, model)
            unknown = False
            for w in wins:
                if _spent(w, th):
                    at = _future((w or {}).get("resets_at"))
                    if at:
                        ends.append(at)
                    else:
                        unknown = True
            if not ends and not unknown:
                continue
            at = None if unknown else max(ends)
            if best is None or (at is not None and (best[1] is None or at < best[1])):
                best = (slug, at)
        return best

    def credential(self, prov: str, slug: str) -> dict | None:
        try:
            if prov == "claude":
                tok = self._claude_auth.token_for(slug)
                return {"token": tok} if tok else None
            if prov == "codex":
                got = self._codex_auth.token_for(slug)
                return {"token": got[0], "account_id": got[1]} if got else None
            cred = agy_stored_auth(slug)
            return {"cred": cred} if agy_refresh_token(cred) else None
        except Exception as e:
            log(f"server: {slug} の認証を用意できません ({type(e).__name__})")
            return None

    def pick(self, prov: str, model: str | None = None, exclude=()) -> dict | None:
        """このリクエストを送るアカウント。{slug, pool, token, …}。無ければ None。"""
        pool = self.pool_of(prov, model)
        for slug in self.candidates(prov, model, exclude):
            cred = self.credential(prov, slug)
            if not cred:
                self.hold(slug, "", ORCH_HOLD_AUTH, "no usable credential")
                with self._lock:
                    self.reprobe.add(slug)
                self.wake.set()
                continue
            self._used[slug] = now()
            self.note_paying(prov, pool, slug)
            if not exclude:          # 1 件だけ別のアカウントで送り直したときは、選択を残す
                self.drop_spent_pin(prov, slug)
            return {"slug": slug, "pool": pool, "model": model, **cred}
        return None

    def drop_spent_pin(self, prov: str, slug: str) -> None:
        """`mag use` で選んだアカウントを使い切って次へ移ったら、以後は自動の順番に戻す。

        Claude の会話はどれもモデル別の枠（Opus・Fable など）で選ぶので、選択を外す判断は
        モデルに関係なく、そのアカウント全体の枠（5h・7d）か上限の記録で行う。7d/Fable だけを
        使い切ったときは残す（ほかのモデルはまだそのアカウントで送れる）。一時的に外している・
        再ログイン待ちのときも残す。枠は選んだあとに読んだ残量で判断する: 選ぶ前の古い記録で
        外すと、空いたと知って選んだ人の選択を、読み直す前に消してしまう。
        """
        v = self.view()
        st = v["state"]
        pin = (st.get("manual_selection") or {}).get(prov)
        if not pin or pin == slug:
            return
        ok, _reset, why = self.usable(prov, pin, "", None, v)
        if ok or why in ("held", "needs re-login"):
            return
        since = float((st.get("manual_since") or {}).get(prov) or 0)
        if why != "cooldown" and (self.usage_of(pin, st).get("ts") or 0) < since:
            return
        with edit_state() as s:
            pins = s.get("manual_selection") or {}
            if pins.get(prov) == pin:
                pins.pop(prov, None)
        log(f"server: 手動で選んだ {pin} を使い切ったので（{why}）、自動の順番に戻します")
        self.invalidate()

    def note_paying(self, prov: str, pool: str, slug: str) -> None:
        with self._lock:
            if self._paying.get((prov, pool)) == slug:
                return
            prev = self._paying.get((prov, pool))
            self._paying[(prov, pool)] = slug
        log(f"server: {prov}{'/' + pool if pool else ''} の枠: {prev or '-'} → {slug}")
        with self._lock:
            payers = {v for (p, _pool), v in self._paying.items() if p == prov}
        with edit_state() as s:
            s.setdefault("paying", {}).setdefault(prov, {})[pool] = slug
            cur = s.get("current")
            cur = dict(cur) if isinstance(cur, dict) else ({"claude": cur} if cur else {})
            # `mag status` の ▶。Claude の会話はどれもモデル別の枠で選ぶので、全体の枠（pool ""）の
            # 持ち主だけを見ていると、もう使っていないアカウントに ▶ が残り続けた
            if not pool or cur.get(prov) not in payers:
                if cur.get(prov) != slug:
                    cur[prov] = slug
                    s["current"] = cur
                    s.setdefault("last_switch_by", {})[prov] = now()
                    s["last_switch"] = now()
        self.invalidate()

    def credentials_changed(self) -> None:
        """登録・貸し出しで認証が入れ替わったかもしれない。覚えているトークンを捨て、認証が理由の除外を解く。"""
        for auth in (self._claude_auth, self._codex_auth):
            with auth._lock:
                auth._tokens.clear()
        with self._lock:
            for key in [k for k, why in self._hold_why.items() if why in ("401", "no usable credential")]:
                self._hold.pop(key, None)
                self._hold_why.pop(key, None)
                self.reprobe.add(key[0])
            self.reprobe.update(slug for slug, u in self._usage.items() if u.get("dead"))
        self.invalidate()
        self.wake.set()

    def hold(self, slug: str, pool: str, seconds: float, why: str) -> None:
        with self._lock:
            self._hold[(slug, pool)] = now() + max(30.0, seconds)
            self._hold_why[(slug, pool)] = why
            self._held_at[(slug, pool)] = now()
        log(f"server: {slug}{'/' + pool if pool else ''} を {max(30.0, seconds):.0f} 秒外します ({why})")

    # ── 上流の応答から分かること ──
    def observe(self, prov: str, pick: dict, status: int, hdr: dict) -> str | None:
        """応答を見て残量を更新する。別のアカウントで送り直すべきなら、その理由を返す。"""
        slug, pool = pick["slug"], pick["pool"]
        try:
            if prov == "claude":
                pool = pick["pool"] = self._seen_claude(slug, pool, hdr, pick.get("model"), pick.get("ua"))
            elif prov == "codex":
                self._seen_codex(slug, hdr)
        except Exception as e:
            log(f"server: 応答ヘッダーを読めません ({type(e).__name__}: {e})")
        if status == 429:
            self.limited(prov, slug, pool, hdr)
            return "429"
        if status == 401:
            auth = self._claude_auth if prov == "claude" else self._codex_auth
            with auth._lock:
                auth._tokens.pop(slug, None)
            self.hold(slug, "", ORCH_HOLD_AUTH, "401")
            with self._lock:
                self.reprobe.add(slug)
                if prov == "codex":
                    self._renew_now.add(slug)
            self.wake.set()
            return "401"
        if status == 403:
            return "403"           # リクエスト側の理由かもしれない。外すかどうかは呼び出し側が決める
        return None

    @staticmethod
    def _windows(hdr: dict) -> dict:
        """応答ヘッダーが伝える枠ごとの値。{"5h": {...}, "7d": {...}, "7d_oi": {...}}

        実際に届く形（2026-12 に確認）:
          anthropic-ratelimit-unified-5h-utilization: 0.25     ← 0〜1 の割合
          anthropic-ratelimit-unified-5h-reset: 1796463600     ← epoch 秒
          anthropic-ratelimit-unified-5h-status: allowed
        5h / 7d 以外の名前（7d_oi など）は、そのリクエストのモデルに掛かるモデル別の枠。
        名前からモデルは分からないので、リクエストのモデルと突き合わせて読む。
        """
        out = {}
        for k, v in hdr.items():
            if not k.startswith(ORCH_RL_PREFIX):
                continue
            name, _, field = k[len(ORCH_RL_PREFIX):].rpartition("-")
            if not name or name == "overage":
                continue
            if field == "utilization":
                with contextlib.suppress(ValueError):
                    out.setdefault(name, {})[field] = float(v)
            elif field == "reset":
                if (ts := _when(v)) is not None:
                    out.setdefault(name, {})[field] = ts
            elif field == "status":
                out.setdefault(name, {})[field] = v.lower()
            elif name.endswith("-at") and field == "limit":      # …-7d_oi-at-limit: true
                out.setdefault(name[:-3], {})["at_limit"] = v.lower() == "true"
        return out

    def _learn_pool(self, pool: str, model: str, ua: str | None) -> None:
        """このモデルには自分の枠がある、と覚える。残量の測り直しで同じモデルへ送るため。"""
        with self._lock:
            old = self._pools.get(pool) or {}
            if old.get("model") == model and (old.get("ua") == ua or now() - (old.get("ts") or 0) < ORCH_POOL_RELEARN):
                return
            self._pools[pool] = {"model": model, "ua": ua, "ts": now()}
            snap = dict(self._pools)
            if not old:
                # 初めて知った枠。長期トークンのアカウントは usage API で読めないので、次の周回で測る
                slugs = {a["slug"] for a in self.view()["accounts"]
                         if provider_of(a) == "claude" and is_long_lived(stored_oauth(a["slug"]))}
                self._force |= slugs
                self.reprobe |= slugs
        with contextlib.suppress(OSError):
            write_json(ORCH_POOLS_PATH, snap)
        if not old:
            log(f"server: モデル別の枠 {pool} を覚えました（{model}）")
            self.wake.set()

    def _seen_claude(self, slug: str, pool: str, hdr: dict, model: str | None = None,
                     ua: str | None = None) -> str:
        """応答ヘッダーの残量を覚える。このリクエストに掛かったモデル別の枠の名前を返す。"""
        wins = {n: d for n, d in self._windows(hdr).items() if "utilization" in d or "reset" in d}
        if not wins:
            return pool
        extra = [n for n in wins if n not in ("5h", "7d")]
        if len(extra) == 1 and model:
            # 名前は usage API からしか分からなかった。長期トークンでは読めないので、モデルから作る
            pool = pool or model_pool_name(model)
            if pool:
                self._learn_pool(pool, model, ua)
        with self._lock:
            u = dict(self._usage.get(slug) or {"ok": True, "five_hour": None, "seven_day": None, "scoped": []})
            u["scoped"] = [dict(x) for x in u.get("scoped") or []]
            for name, d in wins.items():
                key = {"5h": "five_hour", "7d": "seven_day"}.get(name)
                if key:
                    blk = u[key] = dict(u.get(key) or {})
                elif pool and len(extra) == 1:
                    blk = next((x for x in u["scoped"] if x.get("model") == pool), None)
                    if blk is None:
                        blk = {"model": pool}
                        u["scoped"].append(blk)
                else:
                    continue
                if "utilization" in d:
                    val, known = d["utilization"], blk.get("pct")
                    pct = val * 100.0
                    if val > 1.0 and isinstance(known, (int, float)) and abs(val - known) < abs(pct - known):
                        pct = val      # 割合ではなく % で届いた（直前に測った値に近い方を採る）
                    blk["pct"] = round(pct, 2)
                if "reset" in d:
                    blk["resets_at"] = d["reset"]
            u["seen"] = now()
            self._usage[slug] = u
        return pool

    def _seen_codex(self, slug: str, hdr: dict) -> None:
        wins = []
        for key in ("primary", "secondary"):
            try:
                pct = float(hdr[f"x-codex-{key}-used-percent"])
                wm = int(float(hdr.get(f"x-codex-{key}-window-minutes") or 0))
            except (KeyError, ValueError):
                continue
            ra = None
            with contextlib.suppress(TypeError, ValueError):
                ra = now() + float(hdr.get(f"x-codex-{key}-reset-after-seconds"))
            if ra is None:
                with contextlib.suppress(TypeError, ValueError):
                    ra = float(hdr.get(f"x-codex-{key}-reset-at"))
            label = ((f"{wm // 60}h window" if wm < 10080 else f"{wm // 1440}d window") if LANG == "en"
                     else (f"{wm // 60}時間枠" if wm < 10080 else f"{wm // 1440}日枠")) if wm else key
            wins.append({"key": key, "pct": pct, "window_minutes": wm, "resets_at": ra, "label": label})
        if not wins:
            return
        with self._lock:
            self._usage[slug] = {"windows": wins, "ts": now()}
            due = now() - self._recorded.get(slug, 0.0) > 60
            if due:
                self._recorded[slug] = now()
        if due:
            record_limits(slug, {"windows": wins, "ts": now()})    # `mag limits` で見えるようにする

    def limited(self, prov: str, slug: str, pool: str, hdr: dict) -> None:
        """上流が 429 を返した。全体の枠かモデル別の枠かを見分けて、復帰まで外す。"""
        wins = self._windows(hdr) if prov == "claude" else {}
        full = [n for n, d in wins.items() if d.get("status") == "rejected" or d.get("at_limit")]
        claim = (hdr.get(ORCH_RL_PREFIX + "representative-claim") or "").lower()
        kind = next((k for k, n in (("five_hour", "5h"), ("seven_day", "7d")) if n in full),
                    claim if claim in ("five_hour", "seven_day") else None)
        reset = _when(hdr.get(ORCH_RL_PREFIX + "reset"))
        if not reset:
            with contextlib.suppress(TypeError, ValueError):
                reset = now() + float(hdr.get("retry-after"))
        u = self._usage.get(slug) or {}
        if kind:
            # アカウント全体の枠。その枠自身の更新時刻が分かればそれを使う
            reset = _future((wins.get({"five_hour": "5h", "seven_day": "7d"}[kind]) or {}).get("reset")) or _future(reset)
        elif pool and not any(_spent(u.get(k), 99.0) for k in ("five_hour", "seven_day")):
            # モデル別の枠だけが尽きた。ほかのモデルの会話には、このアカウントを使い続ける
            sc = next((x for x in u.get("scoped") or [] if x.get("model") == pool), {})
            own = next((wins[n].get("reset") for n in full if n not in ("5h", "7d")), None)
            until = _future(own) or _future(reset) or _future(sc.get("resets_at")) or now() + ORCH_HOLD_UNKNOWN
            self.hold(slug, pool, until - now(), "429")
            with self._lock:
                self.reprobe.add(slug)
            self.wake.set()
            return
        reset = _future(reset)
        if reset and reset - now() > 120:
            set_cooldown(slug, kind, reset)
            log(f"server: {slug} は上限に達しました（{kind or '429'}）。{fmt_when(reset)} まで外します")
            self.invalidate()
        else:
            self.hold(slug, "", (reset - now()) if reset else ORCH_HOLD_UNKNOWN, "429")
        with self._lock:
            self.reprobe.add(slug)
        self.wake.set()

    # ── 残量の取り直し（Claude の usage API） ──
    def refresh(self, slug: str) -> None:
        self._asked[slug] = now()
        if is_long_lived(stored_oauth(slug)):
            # 長期トークンは使用量 API を読めず、1 トークン送って測る。会話の応答で最近読めていれば送らない
            u = self._usage.get(slug) or {}
            with self._lock:
                forced = slug in self._force
                self._force.discard(slug)
            if (not forced and u.get("ok") and now() - max(u.get("ts") or 0, u.get("seen") or 0) < LONG_PROBE_EVERY
                    and not self.blocked(slug)):
                return
        try:
            p = probe(slug)
        except Exception as e:
            log(f"server: {slug} の残量を取得できません ({type(e).__name__})")
            return
        with self._lock:
            old = self._usage.get(slug) or {}
            if p.get("ok"):
                scoped = list(p.get("scoped") or [])
                if is_long_lived(stored_oauth(slug)):
                    # 測れなかったモデル別の枠は、更新時刻が来るまで前の値を残す
                    got = {sc.get("model") for sc in scoped}
                    scoped += [sc for sc in old.get("scoped") or []
                               if sc.get("model") not in got and _future(sc.get("resets_at"))]
                self._usage[slug] = {"ok": True, "five_hour": p.get("five_hour"), "seven_day": p.get("seven_day"),
                                     "scoped": scoped, "metered": p.get("metered") or {},
                                     "ts": now()}
            elif p.get("dead"):
                self._usage[slug] = {**old, "dead": True, "error": p.get("error"), "ts": now()}
        if p.get("ok"):
            self.release(slug)

    def blocked(self, slug: str) -> bool:
        """このアカウントを、上限の記録（cooldown・429 での除外・使い切った枠）で外しているか。"""
        if cooldown_left(slug) > 0:
            return True
        with self._lock:
            if any(key[0] == slug and why == "429" and self._hold.get(key, 0.0) > now()
                   for key, why in self._hold_why.items()):
                return True
            u = self._usage.get(slug) or {}
        return any(_spent(w, 99.0) for w in [u.get("five_hour"), u.get("seven_day"), *(u.get("scoped") or [])])

    def release(self, slug: str) -> None:
        """測り直した枠が空いていれば、上限で外していたのを戻す（戻り時刻の前でも）。"""
        with self._lock:
            u = dict(self._usage.get(slug) or {})

        def free(wins):
            wins = [w for w in wins if isinstance(w, dict) and isinstance(w.get("pct"), (int, float))]
            return bool(wins) and not any(_spent(w, 99.0) for w in wins)
        back = []
        cd = (state().get("cooldowns") or {}).get(slug)
        if cd and cooldown_left(slug) > 0 and now() - float(cd.get("set_at") or 0) >= ORCH_RELEASE_AFTER:
            kind = cd.get("kind")
            if free([u.get(kind)] if kind in ("five_hour", "seven_day") else [u.get("five_hour"), u.get("seven_day")]):
                with edit_state() as s:
                    (s.get("cooldowns") or {}).pop(slug, None)
                back.append(WINDOW_LABEL.get(kind, kind or "?"))
        with self._lock:
            for (s_, pool), why in list(self._hold_why.items()):
                if (s_ != slug or why != "429" or self._hold.get((s_, pool), 0.0) <= now()
                        or now() - self._held_at.get((s_, pool), 0.0) < ORCH_RELEASE_AFTER):
                    continue
                wins = ([sc for sc in u.get("scoped") or [] if sc.get("model") == pool] if pool
                        else [u.get("five_hour"), u.get("seven_day")])
                if free(wins):
                    self._hold.pop((s_, pool), None)
                    self._hold_why.pop((s_, pool), None)
                    back.append(pool or "429")
        if back:
            self.invalidate()
            log(f"server: {slug} の枠が空いていたので、上限の記録を消して戻しました（{', '.join(back)}）")

    def relook(self, prov: str, model: str | None, exclude=()) -> bool:
        """送れるアカウントが無い。古い記録で外しているアカウントを、その場で測り直す。戻ったものがあれば True。"""
        if prov != "claude":
            return False
        todo = []
        with self._lock:
            for a in self.view()["accounts"]:
                slug = a["slug"]
                if provider_of(a) != "claude" or slug in exclude or now() - self._asked.get(slug, 0.0) < ORCH_RELOOK_EVERY:
                    continue
                u = self._usage.get(slug) or {}
                if now() - max(u.get("ts") or 0, u.get("seen") or 0) < ORCH_RELOOK_AGE:
                    continue               # いま読んだばかりの記録は信じる
                self._asked[slug] = now()
                self._force.add(slug)
                todo.append(slug)
        if not todo:
            return False
        threads = [threading.Thread(target=self.refresh, args=(slug,), daemon=True) for slug in todo]
        for t in threads:
            t.start()
        deadline = now() + ORCH_RELOOK_WAIT
        for t in threads:
            t.join(max(0.0, deadline - now()))
        self.save()
        self.invalidate()
        return bool(self.candidates(prov, model, exclude))

    def codex_limit_blocks(self, slug: str, v: dict | None = None) -> bool:
        """この Codex のアカウントを、上限の記録（使い切った枠・cooldown・429 での除外）で外しているか。"""
        ok, _reset, why = self.usable("codex", slug, "", None, v or self.view())
        if ok or why == "needs re-login":
            return False
        if why == "held":
            with self._lock:
                return any(k[0] == slug and w == "429" and self._hold.get(k, 0.0) > now()
                           for k, w in self._hold_why.items())
        return True

    def measure_codex(self, slug: str) -> None:
        """上限の記録で外している Codex のアカウントを、推論を使わずに測り直す。

        Codex の残量は会話の応答ヘッダーでしか分からず、外したアカウントには会話を送らないので、
        記録が古くなっても戻り時刻まで外したままになる。プランの変更で枠が早く戻ることがある
        （2026-12-17 に pro から promax へ変わって週の枠が戻ったのに、サーバーは 12/15 に
        読んだ 100% を 12/22 まで信じ、Codex の会話をすべて 429 で断っていた）。
        読めないときは、たいていアクセストークンが期限より前に無効にされている（同じ日に
        「token_expired」の 401 だった）。ログインを更新して、もう一度測る。
        """
        self._asked[slug] = now()
        try:
            lim = codex_probe(slug, timeout=30) or {}
        except Exception as e:
            lim = {"error": f"{type(e).__name__}: {e}"}
        wins = [w for w in lim.get("windows") or [] if isinstance(w, dict)]
        if not wins:
            if not lim.get("dead"):
                with self._lock:
                    self._renew_now.add(slug)
                self.wake.set()
            return
        ts = lim.get("ts") or now()
        with self._lock:
            self._usage[slug] = {"windows": wins, "ts": ts}
        record_limits(slug, {"windows": wins, "ts": ts})
        if not any(_spent(w, 99.0) for w in wins):
            back = []
            if cooldown_left(slug) > 0:
                with edit_state() as s:
                    (s.get("cooldowns") or {}).pop(slug, None)
                back.append("cooldown")
            with self._lock:
                for key in [k for k, w in self._hold_why.items() if k[0] == slug and w == "429"]:
                    self._hold.pop(key, None)
                    self._hold_why.pop(key, None)
                    back.append("429")
            pct = max(w.get("pct") or 0 for w in wins)
            log(f"server: {slug} の枠を測り直したら空いていた（{pct:.0f}%）ので戻しました"
                + (f"（{', '.join(back)} の記録を消しました）" if back else ""))
        self.invalidate()

    def renew_rejected_codex(self) -> None:
        """期限の前に 401 で断られた Codex のログインを、すぐ更新する。

        アクセストークンの期限（10 日）より前に、ChatGPT 側で無効にされることがある
        （2026-12-12 に、期限まで 6 日残ったトークンが「expired」で断られ始めた）。期限を見て
        更新するだけでは、期限の 2 日前まで外したままになり、その間の会話は各 PC の
        ログインへ流れていた。更新は 10 分に 1 回まで（refresh token を使い捨てるため）。
        """
        with self._lock:
            todo, self._renew_now = self._renew_now, set()
        for slug in todo:
            a = find_account(slug) or {}
            if (not a or a.get("lent") or now() - self._renewed_at.get(slug, 0.0) < 600
                    or now() - self._renew_failed.get(slug, 0.0) < 3600):
                continue
            self._renewed_at[slug] = now()
            try:
                _auth, dead, checked = codex_fresh_locked(slug, verify=True)
            except Exception as e:
                _auth, dead, checked = None, f"{type(e).__name__}: {e}", False
            if dead:
                self._renew_failed[slug] = now()
                log(f"server: {slug} が断られた（401）か残量を読めないのでログインを更新しようとしましたが、"
                    f"できません（{dead}）。`mag login codex {self.label(slug)}` で入れ直してください")
            elif checked:
                with self._codex_auth._lock:
                    self._codex_auth._tokens.pop(slug, None)
                with self._lock:
                    for key in [k for k, why in self._hold_why.items() if k[0] == slug and why == "401"]:
                        self._hold.pop(key, None)
                        self._hold_why.pop(key, None)
                log(f"server: {slug} が期限の前に断られた（401）か残量を読めないので、ログインを更新しました")
                if self.codex_limit_blocks(slug):
                    self.measure_codex(slug)

    def renew_codex(self) -> None:
        """自前の Codex のログインを、会話が来なくても期限の前に更新する。借り物は貸した PC が更新する。"""
        for a in accounts():
            slug = a["slug"]
            if provider_of(a) != "codex" or a.get("lent") or now() - self._renew_failed.get(slug, 0.0) < 3600:
                continue
            try:
                done, dead = codex_renew_locked(slug)
            except Exception as e:
                done, dead = False, f"{type(e).__name__}: {e}"
            if dead:
                self._renew_failed[slug] = now()
                log(f"server: {slug} のログインを更新できません（{dead}）。"
                    f"`mag login codex {self.label(slug)}` で入れ直すまで、期限が来ると使えなくなります")
            elif done:
                with self._codex_auth._lock:
                    self._codex_auth._tokens.pop(slug, None)
                log(f"server: {slug} のログインを更新しました")

    def poll(self) -> None:
        self.renew_codex()
        accs = accounts()
        threads = [threading.Thread(target=self.refresh, args=(a["slug"],), daemon=True)
                   for a in accs if provider_of(a) == "claude"]
        v = self.view()
        threads += [threading.Thread(target=self.measure_codex, args=(a["slug"],), daemon=True)
                    for a in accs if provider_of(a) == "codex" and self.codex_limit_blocks(a["slug"], v)]
        for t in threads:
            t.start()
        deadline = now() + 40.0
        for t in threads:
            t.join(max(0.0, deadline - now()))
        known = {a["slug"] for a in accs}
        with self._lock:
            for slug in [s for s in self._usage if s not in known]:
                self._usage.pop(slug, None)
        self.save()

    def save(self) -> None:
        with self._lock:
            snap = json.loads(json.dumps(self._usage, default=float))
        with contextlib.suppress(OSError):
            write_json(ORCH_USAGE_PATH, snap)

    def tick(self, interval: float) -> None:
        """サーバーの周回ごとに呼ぶ。必要な分だけ残量を取り直す。"""
        if self._renew_now:
            self.renew_rejected_codex()
        if now() - self._polled >= interval:
            self._polled = now()
            clear_expired_cooldowns()
            self.poll()
            return
        with self._lock:
            todo = set(self.reprobe)
            self.reprobe.clear()
            # 使っている最中で上限が近いアカウントは、短い間隔で見直す
            for (prov, _pool), slug in self._paying.items():
                u = self._usage.get(slug) or {}
                if (prov == "claude" and now() - self._used.get(slug, 0.0) < 300
                        and now() - (u.get("ts") or 0) > 60
                        and any(_spent(b, 80.0) for b in [u.get("five_hour"), u.get("seven_day"),
                                                          *(u.get("scoped") or [])])):
                    todo.add(slug)
        known = {a["slug"] for a in self.view()["accounts"] if provider_of(a) == "claude"}
        # `mag use` で選んだのに上限の記録で外しているアカウント。選んだ人は空いていると知っているのかもしれない
        pin = (self.view()["state"].get("manual_selection") or {}).get("claude")
        if pin in known and now() - self._asked.get(pin, 0.0) > ORCH_RELOOK_EVERY and self.blocked(pin):
            with self._lock:
                self._force.add(pin)
            todo.add(pin)
        # 登録したばかりで残量をまだ知らないアカウント
        todo |= {s for s in known if s not in self._usage and now() - self._asked.get(s, 0.0) > 60}
        for slug in todo & known:
            self.refresh(slug)
        if todo:
            self.save()


def server_select(slug: str, reason: str = "") -> bool:
    """サーバーでの `mag use`: ログインは動かさず、優先して使うアカウントとして記録する。"""
    acct = find_account(slug) or {}
    prov = provider_of(acct) if acct else "claude"
    getter = {"codex": codex_stored_auth, "antigravity": agy_stored_auth}.get(prov, stored_oauth)
    if not acct or not getter(slug):
        print(T(f"✗ {display(acct) if acct else slug}: no stored credential",
                f"✗ {display(acct) if acct else slug}: 認証情報がありません"), file=sys.stderr)
        return False
    set_current(prov, slug, manual=(reason == "manual"))
    log(f"select[{prov}]: {slug} {reason}")
    return True


def server_banner(prov: str) -> str:
    return T("server: an account is chosen for every request — soonest weekly reset first"
             + (", model windows (7d/…) chosen separately" if prov == "claude" else ""),
             "サーバー: リクエストごとに枠を選びます — 週次の更新が近い順"
             + ("、モデル別の枠（7d/…）は別に選びます" if prov == "claude" else ""))


def paying_tags(prov: str, slug: str) -> str:
    """モデル別の枠（Fable など）を、いまこのアカウントから使っている印。"""
    if not server_enabled():
        return ""
    pools = [pool for pool, s in ((state().get("paying") or {}).get(prov) or {}).items() if pool and s == slug]
    lent = (find_account(slug) or {}).get("lent")
    return "".join(f"  \033[35m◆ {p}\033[0m" for p in sorted(pools)) + (
        T(f"  \033[2m↔ lent by {lent}\033[0m", f"  \033[2m↔ {lent} から借用\033[0m") if lent else "")


# ── サーバー本体 ──
def server_run_cli(req: dict) -> tuple[int, dict]:
    """クライアントが打った `mag …` を、サーバーの台帳に対して実行する。"""
    argv = req.get("argv")
    if (not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv)
            or argv[0] not in SERVER_CLI):
        return 400, {"error": "this command cannot be run on the server"}
    env = {**os.environ, "MAGAZINE_SERVER_EXEC": "1", "MAGAZINE_NO_UPDATE_CHECK": "1",
           "PYTHONIOENCODING": "utf-8"}
    if req.get("lang") in ("en", "ja"):
        env["MAGAZINE_LANG"] = req["lang"]
    try:
        r = subprocess.run([sys.executable, os.path.realpath(__file__), *argv],
                           input=str(req.get("stdin") or ""), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=SERVER_CLI_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        return 200, {"rc": 124, "stdout": "", "stderr": "✗ the command timed out on the server\n"}
    except OSError as e:
        return 200, {"rc": 127, "stdout": "", "stderr": f"✗ {e}\n"}
    return 200, {"rc": r.returncode, "stdout": r.stdout, "stderr": r.stderr}


class MagServer(RelayServer):
    """magazine server。鍵を持つクライアントの会話リクエストを、選んだアカウントの認証で上流へ送る。

    /claude/…  → api.anthropic.com（POST /v1/messages… だけ）
    /codex/…   → chatgpt.com（/backend-api/codex/… だけ。WebSocket も通す）
    /_magazine/… → 台帳の操作（CLI の実行）と Antigravity の認証の受け渡し
    """

    MAX_CONNECTIONS = 256

    def __init__(self, host: str, port: int, orch: Orchestrator | None = None):
        super().__init__(port)
        self.host = host
        self.orch = orch or Orchestrator()
        self.conns = set()
        self._conns_lock = threading.Lock()
        self._key = (0.0, None)
        self._use_keys = (0.0, {})     # 会話専用の鍵（鍵 → 名前）
        self._use_seen = {}            # 名前 → 最後にログへ書いた時刻
        self._limited_noted = {}       # (provider, 枠の名前) → 「すべて上限」をログへ書いた時刻

    def server_ctx(self):
        return None                # TLS は使わない（ssh のトンネルか、信頼できる網の中で使う）

    def start(self) -> None:
        super().start()            # 開けるファイル数は RelayServer が引き上げている
        threading.Thread(target=self._loop, name="mag-server-loop", daemon=True).start()

    def _loop(self) -> None:
        while self.alive():
            try:
                self.orch.tick(float(config().get("server_usage_interval") or 300))
                self.sweep()
            except Exception as e:
                log(f"server: 周回処理エラー: {type(e).__name__}: {e}")
            self.orch.wake.wait(1.0)
            self.orch.wake.clear()

    def sweep(self) -> None:
        """Codex の会話は WebSocket 1 本で続く。使うアカウントが変わったら、静かな接続を閉じて張り直させる。"""
        with self._conns_lock:
            conns = list(self.conns)
        if not conns:
            return
        order = self.orch.candidates("codex")
        for c in conns:
            if order and c.slug != order[0] and now() - c.last >= CODEX_IDLE_CLOSE:
                log(f"server(codex): 枠の持ち主が変わったので接続を張り直させます（{c.slug} → {order[0]}）")
                c.close()

    def authorized(self, hdr: dict) -> str | None:
        """この鍵でできること。"admin"（すべて）/ "use"（会話を送るだけ）/ None（通さない）。"""
        at, key = self._key
        if key is None or now() - at > 5.0:
            key = server_key()
            self._key = (now(), key)
        got = hdr.get("x-magazine-key") or ""
        auth = hdr.get("authorization", "")
        if not got and auth.lower().startswith("bearer "):
            got = auth[7:].strip()
        raw = got.encode("utf-8", "replace")
        if key and hmac.compare_digest(raw, key.encode("utf-8")):
            return "admin"
        if not got.startswith(USE_KEY_PREFIX):
            return None
        at, uses = self._use_keys
        if now() - at > 5.0:
            uses = {v["key"]: n for n, v in server_use_keys().items()}
            self._use_keys = (now(), uses)
        name = next((n for k, n in uses.items() if hmac.compare_digest(raw, k.encode("utf-8"))), None)
        if name is None:
            return None
        if now() - self._use_seen.get(name, 0.0) > 3600.0:
            self._use_seen[name] = now()
            log(f"server: 会話専用の鍵 {name} からの接続")
        return "use"

    def _handle(self, client, addr) -> None:
        ups = Upstreams()
        buf = b""
        try:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            while True:
                client.settimeout(SERVER_IO)
                head, buf = _recv_head(client, buf)
                if not head:
                    return
                method, target, hdr, lines = http_parse_head(head)
                path = target.split("?", 1)[0]
                if path == SERVER_PREFIX + "/health":
                    http_reply(client, 200, {"magazine": VERSION, "server": True})
                    continue
                role = self.authorized(hdr)
                if not role:
                    http_reply(client, 401, {"error": "bad or missing magazine key"},
                               extra=("X-Magazine-Fallback: unauthorized",), close=True)
                    return
                if role != "admin" and path.startswith(SERVER_PREFIX + "/"):
                    http_reply(client, 403, {"error": "this key can only send conversations"},
                               extra=("X-Magazine-Fallback: forbidden",), close=True)
                    return
                if "upgrade" in hdr.get("connection", "").lower():
                    self.upgrade(client, method, target, lines, buf)
                    return
                if hdr.get("expect", "").lower() == "100-continue":
                    client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
                body, buf = http_read_body(client, buf, hdr)
                if path.startswith(SERVER_PREFIX + "/"):
                    self.api(client, method, path, body)
                elif target.startswith("/claude/"):
                    self.proxy(client, ups, "claude", method, target[len("/claude"):], lines, body)
                elif target.startswith("/codex/"):
                    self.proxy(client, ups, "codex", method, target[len("/codex"):], lines, body)
                else:
                    http_reply(client, 404, {"error": "unknown path"},
                               extra=("X-Magazine-Fallback: not-served",))
        except (OSError, EOFError, ValueError):
            pass
        except Exception as e:
            log(f"server: 接続処理エラー: {type(e).__name__}: {e}")
        finally:
            ups.close()
            _relay_close(client)

    def all_limited(self, client, prov: str, model: str | None, close: bool = False) -> bool:
        """どのアカウントも上限のとき、そう伝える 429 を返す。返したら True。

        以前はクライアント側の中継へ「送れる先が無い」と返し、中継はその PC のログインで
        送り直していた。そのログインも上限のことが多く、会話はそのログインの 429
        （戻る時刻もそのログインのもの）で止まり、サーバーの枠が尽きたのか分からなかった。
        上限ではない理由（再ログイン待ち・登録が無い）のときは、これまでどおり送り直させる。
        """
        got = self.orch.next_free(prov, model)
        if got is None:
            return False
        slug, at = got
        pool = self.orch.pool_of(prov, model)
        scope = f"{prov}/{pool}" if pool else prov
        who = self.orch.label(slug)
        msg = (T(f"magazine: every {scope} account is at its limit. The first one back is {who} at {fmt_when(at)}.",
                 f"magazine: {scope} のアカウントはすべて上限です。いちばん早く戻るのは {who} で、{fmt_when(at)} です。")
               if at else
               T(f"magazine: every {scope} account is at its limit (no reset time known yet).",
                 f"magazine: {scope} のアカウントはすべて上限です（戻る時刻はまだ分かりません）。"))
        if prov == "claude":
            payload = {"type": "error", "error": {"type": "rate_limit_error", "message": msg}}
        else:
            payload = {"error": {"type": "usage_limit_reached", "message": msg}}
            if at:
                payload["error"].update({"resets_at": int(at), "resets_in_seconds": max(0, int(at - now()))})
        # X-Magazine-Account があれば、古い版の中継もこの応答をそのまま渡す（自分のログインで送り直さない）
        http_reply(client, 429, payload, close=close,
                   extra=("X-Magazine-Account: -", "X-Magazine-Limited: 1", "x-should-retry: false"))
        key = (prov, pool)
        if now() - self._limited_noted.get(key, 0.0) > 600:
            self._limited_noted[key] = now()
            log(f"server: {scope} のアカウントがすべて上限のため、429 を返しました（次は {slug}、{fmt_when(at)}）")
        return True

    def _swap(self, prov: str, pick: dict, body_len: int | None) -> dict:
        host = RELAY_HOST if prov == "claude" else CODEX_UPSTREAM
        swap = {"host": f"Host: {host}", "authorization": f"Authorization: Bearer {pick['token']}"}
        if prov == "codex":
            swap["chatgpt-account-id"] = f"ChatGPT-Account-Id: {pick['account_id']}"
        if body_len is not None:   # 本文を読み切ってから送る通常のリクエスト
            swap.update({"content-length": f"Content-Length: {body_len}", "transfer-encoding": None,
                         "expect": None, "connection": None, "proxy-connection": None, "keep-alive": None})
        return swap

    def _mark(self, rhead: bytes, pick: dict) -> bytes:
        """応答に「どのアカウントの枠で送ったか」を足す（クライアント側の中継が読んで取り除く）。"""
        extra = [f"X-Magazine-Account: {urllib.parse.quote(self.orch.label(pick['slug']))}"]
        if pick["pool"]:
            extra.append(f"X-Magazine-Pool: {urllib.parse.quote(pick['pool'])}")
        return rhead[:-2] + ("\r\n".join(extra) + "\r\n\r\n").encode("latin-1")

    def proxy(self, client, ups: Upstreams, prov: str, method: str, target: str, lines: list, body: bytes) -> None:
        served = (method == "POST" and target.startswith(RELAY_SWAP_PREFIX)) if prov == "claude" \
            else target.startswith(CODEX_RELAY_PREFIX + "/")
        if not served:
            http_reply(client, 404, {"error": "only conversation requests are served"},
                       extra=("X-Magazine-Fallback: not-served",))
            return
        model = body_model(body) if prov == "claude" else None
        tried, refused = [], []
        while True:
            pick = self.orch.pick(prov, model, exclude=tried)
            if not pick and self.orch.relook(prov, model, exclude=tried):
                pick = self.orch.pick(prov, model, exclude=tried)
            if not pick:
                # 断った（403）アカウントがあれば、上限ではなくこのリクエストの問題かもしれない
                if refused or not self.all_limited(client, prov, model):
                    http_reply(client, 503, {"error": "no usable account",
                                             "tried": [self.orch.label(s) for s in tried]},
                               extra=("X-Magazine-Fallback: no-account",))
                return
            tried.append(pick["slug"])
            pick["ua"] = next((ln.split(":", 1)[1].strip() for ln in lines[1:]
                               if ln.lower().startswith("user-agent:")), None)
            head = http_rewrite_head(f"{method} {target} HTTP/1.1", lines, self._swap(prov, pick, len(body)),
                                     drop=SERVER_DROP_HEADERS)
            try:
                sock, rhead, status, rhdr, rbuf = http_exchange(
                    ups, prov, lambda: server_connect_upstream(prov), head, body)
            except (OSError, EOFError, ValueError) as e:
                log(f"server: 上流に届きません ({prov}: {type(e).__name__})")
                http_reply(client, 503, {"error": "upstream unreachable"},
                           extra=("X-Magazine-Fallback: upstream",))
                return
            why = self.orch.observe(prov, pick, status, rhdr)
            if why:
                # この応答は捨てて、同じリクエストを次のアカウントで送り直す
                reuse, framed, rbuf = http_relay_body(sock, _Sink(), rbuf, method, status, rhdr)
                if not reuse or not framed or rbuf:
                    ups.drop(prov)
                if why == "403":
                    refused.append(pick["slug"])
                log(f"server: {pick['slug']} が {why} を返したので、次のアカウントで送り直します")
                continue
            if status < 400:
                for slug in refused:   # ほかのアカウントでは通った = そのアカウント側の問題
                    self.orch.hold(slug, "", ORCH_HOLD_AUTH, "403")
            client.sendall(self._mark(rhead, pick))
            reuse, framed, rbuf = http_relay_body(sock, client, rbuf, method, status, rhdr)
            if not reuse or not framed or rbuf:
                ups.drop(prov)
            if not framed:
                raise EOFError     # 長さの無い応答は、閉じることで終わりを伝える
            return

    def upgrade(self, client, method: str, target: str, lines: list, buf: bytes) -> None:
        """WebSocket（Codex の会話）。繋ぐ時点のアカウントで張り、あとは両方向へそのまま流す。"""
        if not target.startswith("/codex" + CODEX_RELAY_PREFIX + "/"):
            http_reply(client, 404, {"error": "only Codex conversations can be upgraded"},
                       extra=("X-Magazine-Fallback: not-served",), close=True)
            return
        target = target[len("/codex"):]
        tried = []
        up = conn = None
        try:
            while True:
                pick = self.orch.pick("codex", None, exclude=tried)
                if not pick:
                    if not self.all_limited(client, "codex", None, close=True):
                        http_reply(client, 503, {"error": "no usable account"},
                                   extra=("X-Magazine-Fallback: no-account",), close=True)
                    return
                tried.append(pick["slug"])
                try:
                    up = server_connect_upstream("codex")
                    up.sendall(http_rewrite_head(f"{method} {target} HTTP/1.1", lines,
                                                 self._swap("codex", pick, None), drop=SERVER_DROP_HEADERS))
                    rhead, status, rhdr, rbuf = http_read_response(up)
                except (OSError, EOFError, ValueError):
                    http_reply(client, 503, {"error": "upstream unreachable"},
                               extra=("X-Magazine-Fallback: upstream",), close=True)
                    return
                if not self.orch.observe("codex", pick, status, rhdr):
                    break
                _relay_close(up)
                up = None
            client.sendall(self._mark(rhead, pick))
            if status != 101:      # 切り替わらなかった: ふつうの応答として返して終わる
                http_relay_body(up, client, rbuf, method, status, rhdr)
                return
            conn = CodexConn(client, up)
            conn.slug, conn.used = pick["slug"], True
            with self._conns_lock:
                self.conns.add(conn)
            client.settimeout(None)
            up.settimeout(None)
            if rbuf:
                client.sendall(rbuf)
            if buf:
                up.sendall(buf)
            back = threading.Thread(target=codex_back_pipe, args=(up, client, conn, None), daemon=True)
            back.start()
            _pipe(client, up)
            back.join(30)
        finally:
            if conn:
                with self._conns_lock:
                    self.conns.discard(conn)
            _relay_close(up)

    def api(self, client, method: str, path: str, body: bytes) -> None:
        name = path[len(SERVER_PREFIX) + 1:]
        try:
            req = json.loads(body.decode("utf-8")) if body else {}
        except ValueError:
            req = None
        if not isinstance(req, dict):
            http_reply(client, 400, {"error": "the request body must be a JSON object"})
        elif name == "info":
            counts = {}
            for a in self.orch.view()["accounts"]:
                counts[provider_of(a)] = counts.get(provider_of(a), 0) + 1
            http_reply(client, 200, {"magazine": VERSION, "accounts": counts})
        elif name == "cli" and method == "POST":
            status, payload = server_run_cli(req)
            if (req.get("argv") or [""])[0] == "_register":
                self.orch.credentials_changed()
            else:
                self.orch.invalidate()
            http_reply(client, status, payload)
        elif name == "agy" and method == "POST":
            status, payload = self.agy(req)
            http_reply(client, status, payload)
        else:
            http_reply(client, 404, {"error": "unknown path"})

    def agy(self, req: dict) -> tuple[int, dict]:
        """Antigravity には中継の入口が無い。使うアカウントのログインをクライアントへ渡す。"""
        action = req.get("action")
        if action == "credential":
            pick = self.orch.pick("antigravity", str(req.get("model") or "") or None)
            if not pick:
                return 404, {"error": "no usable Antigravity account"}
            return 200, {"slug": pick["slug"], "label": self.orch.label(pick["slug"]), "cred": pick["cred"]}
        if action == "usage":
            slug, wins = req.get("slug"), req.get("windows")
            acct = find_account(slug) if isinstance(slug, str) else None
            if not acct or provider_of(acct) != "antigravity" or not isinstance(wins, list):
                return 400, {"error": "unknown account or malformed usage"}
            try:
                ts = float(req.get("ts") or now())
            except (TypeError, ValueError):
                ts = now()
            record_limits(slug, {"windows": wins, "ts": ts})
            self.orch.invalidate()
            return 200, {"ok": True}
        return 400, {"error": "unknown action"}


def server_listening(timeout: float = 1.0) -> bool:
    host, port = server_addr()
    try:
        with socket.create_connection(("127.0.0.1" if host in ("", "0.0.0.0") else host, port),
                                      timeout=timeout) as c:
            c.settimeout(timeout)
            c.sendall(f"GET {SERVER_PREFIX}/health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
            _head, status, hdr, _buf = http_read_response(c)
            return status == 200 and "x-magazine-server" in hdr
    except (OSError, EOFError, ValueError):
        return False


def cmd_server(args) -> int:
    """magazine server の on / off / status / run / key。"""
    action = args.action or "status"
    if action == "run":
        if not server_enabled():
            print(T("✗ the server is off — `mag server on` first", "✗ サーバーは無効です。先に `mag server on`"),
                  file=sys.stderr)
            return 1
        if server_listening(0.3):
            print(T("the server is already running", "サーバーはすでに動いています"))
            return 0
        srv = MagServer(*server_addr())
        srv.start()
        print(T(f"magazine server listening on {srv.host}:{srv.port} (Ctrl-C to stop)",
                f"magazine server: {srv.host}:{srv.port} で待ち受け中（Ctrl-C で停止）"))
        try:
            while srv.alive():
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        srv.stop()
        return 0
    if action == "key":
        name, revoke = getattr(args, "key_for", None), getattr(args, "revoke", None)
        if name or revoke or getattr(args, "list_keys", False):
            uses = server_use_keys()
            if revoke:
                if revoke not in uses:
                    print(T(f"✗ no conversation-only key named {revoke}", f"✗ {revoke} という会話専用の鍵はありません"), file=sys.stderr)
                    return 1
                uses.pop(revoke)
                kc_write(SERVER_SERVICE, "use-keys", uses)
                log(f"server: 会話専用の鍵 {revoke} を取り消しました")
                print(T(f"✓ revoked: {revoke}", f"✓ 取り消しました: {revoke}"))
                return 0
            if not name:
                for n, v in sorted(uses.items()):
                    print(f"{n}\t{time.strftime('%Y-%m-%d', time.localtime(v.get('created_at') or 0))}")
                if not uses:
                    print(T("(no conversation-only keys)", "（会話専用の鍵はありません）"), file=sys.stderr)
                return 0
            if not USE_KEY_NAME_RE.fullmatch(name):
                print(T("✗ a key name is 1-32 characters of a-z, 0-9, - and _",
                        "✗ 鍵の名前は a-z・0-9・-・_ の 1〜32 文字です"), file=sys.stderr)
                return 1
            if name not in uses or getattr(args, "rotate", False):
                uses[name] = {"key": USE_KEY_PREFIX + secrets.token_urlsafe(32), "created_at": now()}
                kc_write(SERVER_SERVICE, "use-keys", uses)
                log(f"server: 会話専用の鍵 {name} を作りました")
            print(uses[name]["key"])
            return 0
        key = server_key()
        if getattr(args, "rotate", False) or not key:
            if key:
                print(T("# new key — connected machines must run `mag connect` again",
                        "# 鍵を作り直しました — 接続中の PC は `mag connect` をやり直してください"), file=sys.stderr)
            key = "mgz_" + secrets.token_urlsafe(32)
            kc_write(SERVER_SERVICE, "server", {"key": key, "created_at": now()})
        print(key)
        return 0
    if action == "off":
        if not server_enabled():
            print(T("the server is already off", "サーバーはすでに OFF です"))
            return 0
        with edit_state() as s:
            s.setdefault("server", {})["enabled"] = False
        relay_stop_if_unused("server", "mag server off")
        print(T("✓ magazine server off. This machine switches accounts by itself again.",
                "✓ magazine server OFF。この PC は従来どおり自分でアカウントを切り替えます。"))
        return 0
    if action == "on":
        host = getattr(args, "bind", None) or server_conf().get("bind") or "127.0.0.1"
        port = int(getattr(args, "port", None) or server_conf().get("port") or SERVER_DEFAULT_PORT)
        key = server_key()
        if not key:
            key = "mgz_" + secrets.token_urlsafe(32)
            kc_write(SERVER_SERVICE, "server", {"key": key, "created_at": now()})
        with edit_state() as s:
            s["server"] = {"enabled": True, "bind": host, "port": port}
        err = None
        if not server_listening():
            os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
            err = relay_service_start()
            until = time.monotonic() + RELAY_START_WAIT
            while not err and not server_listening(0.3):
                if time.monotonic() > until:
                    err = T("the service started but is not listening; see the log", "サービスは起動しましたが待ち受けていません。ログを確認してください")
                    break
                time.sleep(0.2)
        print(T(f"✓ magazine server on: {host}:{port}", f"✓ magazine server ON: {host}:{port}"))
        if err:
            print(T(f"  ⚠ not running in the background ({err}). Keep `mag server run` running yourself.",
                    f"  ⚠ 常駐できていません（{err}）。`mag server run` を自分で動かし続けてください。"), file=sys.stderr)
        loopback = host in ("127.0.0.1", "localhost")
        print(T("  On each machine that should use these accounts:", "  アカウントを使う PC ごとに:"))
        print(f"    mag connect ssh://<{T('this host', 'この PC の ssh 名')}>" + (f" --server-port {port}" if port != SERVER_DEFAULT_PORT else "")
              + f" --key {key}")
        if not loopback:
            print(f"    mag connect http://<{T('this host', 'この PC')}>:{port} --key {key}")
            print(T("  ⚠ Plain HTTP: prompts and the key cross the network unencrypted. Use it only on a network"
                    " you trust (VPN); ssh:// needs no open port.",
                    "  ⚠ 平文の HTTP です。会話の中身と鍵が暗号化されずに流れます。信頼できる網（VPN）の中だけで"
                    "使ってください。ssh:// ならポートを開ける必要はありません。"))
        print(T("  Register accounts with `mag login PROVIDER ALIAS` (here, or from a connected machine).",
                "  アカウントの登録は `mag login PROVIDER ALIAS`（ここでも、接続した PC からでも）。"))
        return 0 if not err else 1
    # status
    on = server_enabled()
    host, port = server_addr()
    print(T(f"magazine server: {'on' if on else 'off'}", f"magazine server: {'ON' if on else 'OFF'}"))
    rc = 0
    if on:
        up, key = server_listening(), server_key()
        rc |= int(not (up and key))
        print(T(f"  listening: {'yes' if up else 'NO — `mag server on` (or keep `mag server run` running)'} ({host}:{port})",
                f"  待ち受け: {'OK' if up else 'なし — `mag server on`（または `mag server run` を動かす）'} ({host}:{port})"))
        print(T(f"  key: {'set' if key else 'missing — `mag server key`'}"
                + (f" (fingerprint {hashlib.sha256(key.encode()).hexdigest()[:8]})" if key else ""),
                f"  鍵: {'あり' if key else 'なし — `mag server key`'}"
                + (f"（指紋 {hashlib.sha256(key.encode()).hexdigest()[:8]}）" if key else "")))
        paying = state().get("paying") or {}
        for prov in ("claude", "codex", "antigravity"):
            n = len(accounts_of(prov))
            if not n:
                continue
            now_on = ", ".join(f"{pool or T('all models', '全体')}: {label_of(slug)}"
                               for pool, slug in sorted((paying.get(prov) or {}).items()) if find_account(slug))
            print(f"  {prov}: {n}" + (T(f"   in use — {now_on}", f"   使用中 — {now_on}") if now_on else ""))
    if rem := remote_conf():
        up = remote_health(remote_link())
        rc |= int(not up)
        print(T(f"connected to: {rem['url']} ({'reachable' if up else 'NOT reachable'})",
                f"接続先: {rem['url']}（{'到達可' if up else '届きません'}）"))
    return rc


# ── クライアント側: サーバーへの接続 ──
class RemoteError(Exception):
    pass


_REMOTE_KEY = [0.0, None]


def remote_key() -> str:
    """接続先の鍵（キーチェーンを毎回引かないよう、少しの間だけ覚えておく）。"""
    if _REMOTE_KEY[1] is None or now() - _REMOTE_KEY[0] > 30.0:
        key = (kc_read(SERVER_SERVICE, "client") or {}).get("key") or ""
        if key or not _REMOTE_KEY[1]:
            _REMOTE_KEY[:] = [now(), key]
        else:
            # 読めなかっただけかもしれない（切断したなら接続先の設定も消えている）。鍵を空にすると
            # 会話が黙ってこの PC のログインの枠へ流れるので、覚えている鍵を使い、すぐ読み直す
            _REMOTE_KEY[0] = now() - 28.0
    return _REMOTE_KEY[1]


class RemoteLink:
    """接続先の magazine server（行き先と鍵）。"""

    _down_until = 0.0              # 届かなかった直後は試さずに直接送る（全接続で共有）
    _warned = {}

    def __init__(self, conf: dict, key: str):
        self.url = conf.get("url") or ""
        u = urllib.parse.urlparse(self.url)
        if u.scheme == "ssh":      # ssh のトンネルの手元側へ繋ぐ
            self.tls, self.host, self.base = False, "127.0.0.1", ""
            self.port = int(conf.get("tunnel_port") or SERVER_TUNNEL_PORT)
        else:
            self.tls = u.scheme == "https"
            self.host = u.hostname or ""
            self.port = u.port or (443 if self.tls else 80)
            self.base = u.path.rstrip("/")
        self.hostport = self.host if self.port == (443 if self.tls else 80) else f"{self.host}:{self.port}"
        self.key = key or ""

    def connect(self, timeout: float = 10.0):
        raw = socket.create_connection((self.host, self.port), timeout=timeout)
        raw.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if self.tls:
            return tls_wrap(raw, self.host)
        raw.settimeout(SERVER_IO)
        return raw

    def available(self) -> bool:
        return now() >= RemoteLink._down_until

    def fallback(self, why: str, hold: float = 0.0) -> None:
        """サーバーを使えなかった。この PC のログインの枠で送ることを（たまに）知らせる。"""
        if hold:
            RemoteLink._down_until = now() + hold
        if now() - RemoteLink._warned.get(why, 0.0) > 3600:
            RemoteLink._warned[why] = now()
            log(f"remote: サーバーを使えないため、この PC のログインの枠で送信します ({why})")
            notify("🔫 claude-magazine", T(f"magazine server unavailable ({why}); using this machine's own sign-in",
                                           f"magazine server を使えないため、この PC のログインの枠で送信しています（{why}）"))

    def request(self, method: str, path: str, payload=None, timeout: float = 30.0) -> tuple[int, dict, bytes]:
        """サーバーの API を 1 回呼ぶ。(状態, ヘッダー, 本文)"""
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        head = [f"{method} {self.base}{path} HTTP/1.1", f"Host: {self.hostport}",
                f"Authorization: Bearer {self.key}", "Connection: close"]
        if payload is not None:
            head += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
        sock = self.connect(min(timeout, 10.0))
        try:
            sock.settimeout(timeout)
            sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)
            _rhead, status, rhdr, rbuf = http_read_response(sock)
            if "chunked" in rhdr.get("transfer-encoding", "").lower() or rhdr.get("content-length") is not None:
                data, _rest = http_read_body(sock, rbuf, rhdr)
            else:
                data = bytearray(rbuf)
                while chunk := sock.recv(65536):
                    data += chunk
            return status, rhdr, bytes(data)
        finally:
            _relay_close(sock)


def remote_link() -> RemoteLink:
    return RemoteLink(remote_conf() or {}, remote_key())


def remote_health(link: RemoteLink, timeout: float = 2.0) -> bool:
    try:
        status, hdr, _body = link.request("GET", SERVER_PREFIX + "/health", None, timeout)
        return status == 200 and "x-magazine-server" in hdr
    except (OSError, EOFError, ValueError):
        return False


_REMOTE_PAYING = {}


def remote_note_paying(prov: str, label: str, pool: str) -> None:
    """サーバーが選んだアカウントを控える（statusLine の表示用）。変わったときだけ書く。"""
    if not label or _REMOTE_PAYING.get((prov, pool)) == label:
        return
    _REMOTE_PAYING[(prov, pool)] = label
    with contextlib.suppress(Exception):
        with edit_state() as s:
            s.setdefault("remote_paying", {}).setdefault(prov, {})[pool] = {"label": label, "at": now()}


_REMOTE_DIRECT = {}


def remote_note_direct(prov: str, why: str) -> None:
    """サーバーに繋いでいるのに、会話をサーバーへ回さなかった。理由ごとに 1 時間に 1 回、件数を残す。

    回さないこと自体は正しい場合がある（送り主が自分で選んだ認証）。ただ記録が無いと、
    この PC のログインの枠が減った理由を後から調べられない。
    """
    count, at = _REMOTE_DIRECT.get((prov, why), (0, 0.0))
    count += 1
    if now() - at > 3600:
        log(f"remote[{prov}]: 会話をサーバーへ回さずに送りました（{why}、前回の記録から {count} 件）")
        count, at = 0, now()
    _REMOTE_DIRECT[(prov, why)] = (count, at)


# ── クライアント側: 中継の経路（会話だけをサーバーへ、ほかは直接） ──
def remote_send(client, ups: Upstreams, link: RemoteLink, prov: str, method: str, target: str,
                lines: list, body: bytes, length: str | None) -> bool:
    """会話リクエストをサーバーへ送り、応答をそのまま返す。

    False を返すのは、サーバーを使えず、クライアントへまだ何も返していないとき
    （呼び出し側が、この PC のログインで直接送り直す）。
    """
    head = http_rewrite_head(f"{method} {link.base}/{prov}{target} HTTP/1.1", lines,
                             {"host": f"Host: {link.hostport}", "authorization": f"Authorization: Bearer {link.key}",
                              "content-length": length, "transfer-encoding": None, "expect": None})
    # サーバーの再起動は数秒で終わる。その間に来た会話をこの PC のログインへ回すと、そのログインが
    # 上限に達しているとき 429（待っても直らない失敗）になる。短く待ってサーバーへ送り直す。
    for wait in (*REMOTE_RETRY_WAITS, None):
        try:
            sock, rhead, status, rhdr, rbuf = http_exchange(ups, "server", link.connect, head, body)
        except (OSError, EOFError, ValueError) as e:
            if wait is not None:
                time.sleep(wait)
                continue
            link.fallback(T("cannot reach it", "届きません") + f": {type(e).__name__}", hold=REMOTE_DOWN_HOLD)
            return False
        label = rhdr.get("x-magazine-account")
        if label:
            break
        # サーバー自身の返事（使える枠が無い・鍵が違う）か、途中の機器の返事
        try:
            reuse, framed, rbuf = http_relay_body(sock, _Sink(), rbuf, method, status, rhdr)
        except (OSError, EOFError, ValueError):
            reuse = False
        if not reuse or not framed or rbuf:
            ups.drop("server")
        why = rhdr.get("x-magazine-fallback")
        down = not why and status in REMOTE_GATEWAY_DOWN
        if down and wait is not None:
            time.sleep(wait)
            continue
        link.fallback(why or f"HTTP {status}", hold=60.0 if why == "unauthorized" else REMOTE_DOWN_HOLD if down else 0.0)
        return False
    if not rhdr.get("x-magazine-limited"):   # すべて上限の知らせは、払ったアカウントではない
        remote_note_paying(prov, urllib.parse.unquote(label), urllib.parse.unquote(rhdr.get("x-magazine-pool") or ""))
    client.sendall(http_strip_headers(rhead, "x-magazine-"))
    reuse, framed, rbuf = http_relay_body(sock, client, rbuf, method, status, rhdr)
    if not reuse or not framed or rbuf:
        ups.drop("server")
    if not framed:
        raise EOFError
    return True


def remote_upgrade(client, buf: bytes, prov: str, link: RemoteLink | None, first: str, target: str,
                   lines: list, host: str, connect_direct) -> None:
    """WebSocket への切り替え。サーバー経由で張れなければ、直接張る。以後は両方向へそのまま流す。"""
    up = None
    try:
        if link is not None and link.available():
            try:
                up = link.connect()
                up.sendall(http_rewrite_head(f"{first.split(' ', 1)[0]} {link.base}/{prov}{target} HTTP/1.1", lines,
                                             {"host": f"Host: {link.hostport}",
                                              "authorization": f"Authorization: Bearer {link.key}"}))
                rhead, status, rhdr, rbuf = http_read_response(up)
                if rhdr.get("x-magazine-limited"):
                    # サーバーのアカウントがすべて上限。この PC のログインで張り直さずに、そう伝える
                    client.sendall(http_strip_headers(rhead, "x-magazine-"))
                    http_relay_body(up, client, rbuf, first.split(" ", 1)[0], status, rhdr)
                    return
                if status == 101 and rhdr.get("x-magazine-account"):
                    remote_note_paying(prov, urllib.parse.unquote(rhdr["x-magazine-account"]), "")
                    client.sendall(http_strip_headers(rhead, "x-magazine-") + rbuf)
                else:
                    link.fallback(rhdr.get("x-magazine-fallback") or f"HTTP {status}")
                    _relay_close(up)
                    up = None
            except (OSError, EOFError, ValueError) as e:
                # ここでは全体を止めない（hold なし）。止めると、その間の Claude の会話まで直接送られる
                link.fallback(T("cannot reach it", "届きません") + f": {type(e).__name__}")
                _relay_close(up)
                up = None
        if up is None:
            up = connect_direct()
            up.sendall(http_rewrite_head(first, lines, {"host": f"Host: {host}"}))
        up.settimeout(None)
        if buf:
            up.sendall(buf)
        back = threading.Thread(target=_pipe, args=(up, client), daemon=True)
        back.start()
        _pipe(client, up)
        back.join(30)
    finally:
        _relay_close(up)


def remote_relay_loop(client, buf: bytes, prov: str, is_live, connect_direct) -> None:
    """magazine server に繋いでいるときの中継。リクエストを 1 件ずつ読んで行き先を決める。

    この PC のログインで送られた会話リクエストだけをサーバーへ回す（サーバーが枠を選ぶ）。
    それ以外、またはサーバーを使えないときは、元の宛先へそのまま送る。
    """
    ups = Upstreams()
    host = RELAY_HOST if prov == "claude" else CODEX_UPSTREAM
    link, seen = None, None
    try:
        while True:
            head, buf = _recv_head(client, buf)
            if head is None:
                return
            # 接続は長く使い回される。その間に接続先や鍵が変わっても、次のリクエストから従う
            conf, key = remote_conf(), remote_key()
            if (conf, key) != seen:
                seen = (conf, key)
                link = RemoteLink(conf, key) if conf else None
                ups.drop("server")
            method, target, hdr, lines = http_parse_head(head)
            bearer = hdr.get("authorization", "")
            bearer = bearer[7:] if bearer.lower().startswith("bearer ") else None
            mine = (method == "POST" and target.startswith(RELAY_SWAP_PREFIX)) if prov == "claude" \
                else target.startswith(CODEX_RELAY_PREFIX + "/")
            ours = bool(mine and bearer and link and is_live(bearer))
            swap = bool(ours and link.key)
            if mine and bearer and link and not swap:
                remote_note_direct(prov, "サーバーの鍵を読めない" if ours else "この PC のログインではない認証")
            first = f"{method} {target} HTTP/1.1"
            if "upgrade" in hdr.get("connection", "").lower():
                remote_upgrade(client, buf, prov, link if swap else None, first, target, lines, host, connect_direct)
                return
            if hdr.get("expect", "").lower() == "100-continue":
                client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            framed_request = "content-length" in hdr or "transfer-encoding" in hdr
            body, buf = http_read_body(client, buf, hdr)
            length = f"Content-Length: {len(body)}" if framed_request else None
            if swap and link.available() and remote_send(client, ups, link, prov, method, target, lines, body, length):
                continue
            direct = http_rewrite_head(first, lines, {"host": f"Host: {host}", "content-length": length,
                                                      "transfer-encoding": None, "expect": None})
            sock, rhead, status, rhdr, rbuf = http_exchange(ups, "direct", connect_direct, direct, body)
            client.sendall(rhead)
            reuse, framed, rbuf = http_relay_body(sock, client, rbuf, method, status, rhdr)
            if not reuse or not framed or rbuf:
                ups.drop("direct")
            if not framed:
                return
    except (OSError, EOFError, ValueError):
        pass
    finally:
        ups.close()


# ── クライアント側: ssh のトンネル ──
_TUNNEL = {"proc": None, "cmd": None, "tried": 0.0, "started": 0.0, "quiet": False}


def tunnel_command(conf: dict | None) -> list | None:
    """ssh:// で繋ぐ設定なら、トンネルを張る ssh のコマンド。"""
    conf = conf or {}
    u = urllib.parse.urlparse(conf.get("url") or "")
    if u.scheme != "ssh" or not u.hostname:
        return None
    dest = (f"{u.username}@" if u.username else "") + u.hostname
    local = int(conf.get("tunnel_port") or SERVER_TUNNEL_PORT)
    far = int(conf.get("server_port") or SERVER_DEFAULT_PORT)
    return (["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
             "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
             "-L", f"127.0.0.1:{local}:127.0.0.1:{far}"]
            + (["-p", str(u.port)] if u.port else []) + [dest])


def tunnel_stop() -> None:
    proc, _TUNNEL["proc"] = _TUNNEL["proc"], None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def tunnel_supervise() -> None:
    """中継サービスの周回ごとに呼ぶ。トンネルが要るなら張り、落ちていたら張り直す。"""
    cmd = tunnel_command(remote_conf())
    proc = _TUNNEL["proc"]
    if proc is not None and (proc.poll() is not None or cmd != _TUNNEL["cmd"]):
        # すぐ落ちた（接続先に届かない・認証できない）なら、次は間隔を空ける
        _TUNNEL["quiet"] = now() - _TUNNEL["started"] < 30
        tunnel_stop()
        proc = None
    if cmd is None or proc is not None or now() - _TUNNEL["tried"] < (30 if _TUNNEL["quiet"] else 3):
        return
    _TUNNEL["tried"] = now()
    if remote_health(remote_link(), 1.0):
        return                     # 別のプロセスが張ったトンネルが生きている
    try:
        _TUNNEL["proc"] = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL)
    except OSError as e:
        log(f"tunnel: ssh を起動できません ({e})")
        _TUNNEL["quiet"] = True
        return
    _TUNNEL.update({"cmd": cmd, "started": now()})
    if not _TUNNEL["quiet"]:
        log(f"tunnel: {cmd[-1]} へ ssh のトンネルを張ります")


def remote_wait(link: RemoteLink, timeout: float = 20.0, say: bool = False) -> str | None:
    """サーバーに届くのを待つ。届かない理由を返す。

    ssh 経由で、常駐のトンネルがまだ無ければ、このコマンドの間だけ自分で張る。
    URL で繋ぐときは、timeout まで確かめ直す。サーバーの PC がメモリ不足などで詰まると、
    動いていても 2 秒では答えないことがあり、それを「応答がない」と言わないため。
    say なら、待ち始めたことを stderr に出す（黙って 20 秒止まると、固まったように見える）。
    """
    if remote_health(link):
        return None
    cmd = tunnel_command(remote_conf())
    if cmd is None:
        if say:
            print(T(f"waiting for {link.url} to answer (up to {timeout:g} s)…",
                    f"{link.url} の応答を待っています（最大 {timeout:g} 秒）…"), file=sys.stderr)
        until = time.monotonic() + timeout
        while (left := until - time.monotonic()) > 0:
            time.sleep(min(1.0, left))
            left = until - time.monotonic()
            if left > 0 and remote_health(link, min(5.0, left)):
                return None
        return T(f"no answer from {link.url} (waited {timeout:g} s)",
                 f"{link.url} から応答がありません（{timeout:g} 秒待ちました）")
    import atexit
    proc, spawned = None, 0
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if proc is None or proc.poll() is not None:
            if spawned >= 3:
                break
            spawned += 1
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE)
            except OSError as e:
                return f"ssh: {e}"
            atexit.register(lambda p=proc: p.poll() is None and p.terminate())
        time.sleep(0.3)
        if remote_health(link, 1.0):
            return None
    detail = ""
    if proc is not None and proc.poll() is not None:
        with contextlib.suppress(Exception):
            detail = (proc.stderr.read() or b"").decode(errors="replace").strip().splitlines()[-1]
    return T(f"could not reach the server through {cmd[-1]}" + (f" ({detail})" if detail else
             " — is `mag server on` done there?"),
             f"{cmd[-1]} 経由でサーバーに届きません" + (f"（{detail}）" if detail else
             " — 接続先で `mag server on` は済んでいますか"))


# ── クライアント側: コマンド ──
def remote_cli(argv: list, stdin: str | None = None) -> int:
    """`mag …` をサーバーで実行し、結果をそのまま表示する。"""
    link = remote_link()
    try:
        if err := remote_wait(link, say=True):
            raise RemoteError(err)
        status, _hdr, body = link.request("POST", SERVER_PREFIX + "/cli",
                                          {"argv": argv, "lang": LANG, "stdin": stdin},
                                          timeout=SERVER_CLI_TIMEOUT + 20)
        data = json.loads(body.decode("utf-8")) if body else {}
    except (RemoteError, OSError, EOFError, ValueError) as e:
        print(T(f"✗ magazine server ({link.url}): {e}", f"✗ magazine server（{link.url}）: {e}"), file=sys.stderr)
        return 1
    if status != 200 or not isinstance(data, dict):
        why = (data.get("error") if isinstance(data, dict) else None) or f"HTTP {status}"
        if status == 401:
            why = T("the server rejected the key — run `mag connect` again",
                    "サーバーが鍵を受け付けませんでした — `mag connect` をやり直してください")
        print(T(f"✗ magazine server ({link.url}): {why}", f"✗ magazine server（{link.url}）: {why}"), file=sys.stderr)
        return 1
    sys.stdout.write(data.get("stdout") or "")
    sys.stderr.write(data.get("stderr") or "")
    return int(data.get("rc") or 0)


def remote_own_login_hint(prov: str, alias: str) -> str:
    return T(f"✗ connected to a magazine server: register with `mag login {prov} {alias}`.\n"
             f"  The server needs a sign-in of its own; sharing the one this machine uses would sign both out"
             f" (refresh tokens are single-use).",
             f"✗ magazine server に接続中です。登録は `mag login {prov} {alias}` で行ってください。\n"
             f"  サーバーには専用のログインが必要です。この PC が使っているログインを共有すると、"
             f"両方がログアウトされます（refresh token が使い捨てのため）。")


def cmd_register_stdin() -> int:
    """（内部）標準入力で渡されたログイン結果を登録する。サーバーがクライアントの代わりに実行する。"""
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        req = None
    if not isinstance(req, dict) or req.get("provider") not in ("claude", "codex", "antigravity"):
        print("✗ malformed registration request", file=sys.stderr)
        return 2
    prov, alias = req["provider"], str(req.get("alias") or "").strip()
    if req.get("check"):
        return login_precheck(prov, alias)
    cred, ident = req.get("cred"), req.get("ident")
    if req.get("long_lived"):
        if (prov != "claude" or not isinstance(cred, dict) or not isinstance(cred.get("accessToken"), str)
                or not LONG_TOKEN_RE.fullmatch(cred["accessToken"])):
            print("✗ malformed registration request", file=sys.stderr)
            return 2
        email = req.get("email")
        if email is not None and not isinstance(email, str):
            print("✗ malformed registration request", file=sys.stderr)
            return 2
        return long_token_register(alias, long_token_oauth(cred["accessToken"]), (email or "").strip() or None)
    if req.get("unlend"):
        return lend_withdraw(prov, ident if isinstance(ident, dict) else {})
    if req.get("lent"):
        if prov == "antigravity" or not isinstance(cred, dict) or not isinstance(ident, dict) or not ident.get("email"):
            print("✗ malformed registration request", file=sys.stderr)
            return 2
        return lend_register(prov, alias, cred, ident, str(req["lent"]))
    if not alias or not isinstance(cred, dict) or not isinstance(ident, dict) or not ident.get("email"):
        print("✗ malformed registration request", file=sys.stderr)
        return 2
    if err := alias_reserved_error(alias):
        print(f"✗ {err}", file=sys.stderr)
        return 1
    return login_register(prov, alias, cred, ident)


# ── この PC のログインをサーバーへ貸す ──
# この PC のアプリが使っているログインは、サーバーへ移せない（更新用のトークンは使い捨てで、
# 持ち主を 2 人にすると片方が失効する）。代わりに、有効期限つきのアクセストークンだけを
# サーバーへ渡す。更新するのはこれまでどおりこの PC のアプリで、更新されるたびに渡し直す。
# サーバーは、そのアカウントの自前のログインを持っていない間だけ、借りたトークンで枠を使う。
# この PC が長く止まるとトークンが切れ、そのアカウントはサーバーから使えなくなる
# （`mag login` でサーバーに自前のログインを持たせれば、借りる必要がなくなる）。
LEND_CHECK = 60.0              # この PC のログインが更新されたかを見る間隔
LEND_REPEAT = 1800.0           # 変わっていなくても渡し直す間隔（サーバー側で消された場合に備える）
_LEND = {}                     # provider -> {"token", "sent", "checked"}


def lend_enabled(conf: dict | None) -> bool:
    return bool(conf) and conf.get("lend", True) is not False


def lend_payload(prov: str) -> dict | None:
    """サーバーへ貸す内容。貸せるログインが無ければ None。更新用のトークンは含めない。"""
    if prov == "claude":
        o = current_oauth() or {}
        tok = o.get("accessToken")
        if not tok or (o.get("expiresAt") or 0) / 1000.0 - now() < 300:
            return None
        email = identify_claude_token(tok)
        if not email:
            return None
        cred = {k: o[k] for k in ("accessToken", "expiresAt", "scopes", "subscriptionType", "rateLimitTier") if k in o}
        ident = {"email": email}
    else:
        auth = codex_live_auth() or {}
        t = auth.get("tokens") or {}
        if auth.get("auth_mode") == "apikey" or auth.get("OPENAI_API_KEY") or not t.get("access_token"):
            return None
        if (jwt_claims(t["access_token"]).get("exp") or 0) - now() < 300:
            return None
        ident = codex_identity(auth)
        if ident.get("email") in (None, "unknown"):
            return None
        cred = {"tokens": {k: t[k] for k in ("access_token", "id_token", "account_id") if t.get(k)},
                "last_refresh": auth.get("last_refresh")}
    mine = next((a for a in accounts_of(prov) if (a.get("email") or "").lower() == ident["email"].lower()), None)
    alias = display(mine) if mine else ident["email"].split("@")[0]
    return {"provider": prov, "alias": alias, "cred": cred, "ident": ident, "lent": socket.gethostname().split(".")[0]}


def lend_one(prov: str) -> str | None:
    """この PC のログインをサーバーへ渡す。返り値: "lent" / "owned"（サーバーが自前で持っている）/ None。"""
    try:
        payload = lend_payload(prov)
    except Exception as e:
        log(f"lend[{prov}]: ログインを読めません ({type(e).__name__})")
        return None
    if not payload:
        return None
    token = payload["cred"].get("accessToken") or payload["cred"]["tokens"]["access_token"]
    try:
        status, _hdr, body = remote_link().request(
            "POST", SERVER_PREFIX + "/cli", {"argv": ["_register"], "stdin": json.dumps(payload)}, timeout=30.0)
        data = json.loads(body.decode("utf-8")) if status == 200 else {}
    except (OSError, EOFError, ValueError):
        return None
    out = (data.get("stdout") or "").strip().splitlines()
    result = out[-1] if data.get("rc") == 0 and out and out[-1] in ("lent", "owned") else None
    if result:
        before = (_LEND.get(prov) or {}).get("token")
        _LEND[prov] = {"token": token, "sent": now(), "checked": now()}
        if result == "lent" and before != token:
            log(f"lend[{prov}]: この PC のログイン（{payload['ident']['email']}）をサーバーへ貸しました")
            with contextlib.suppress(Exception):
                with edit_state() as s:
                    s.setdefault("remote_lent", {})[prov] = payload["ident"]["email"]
    return result


def lend_tick() -> None:
    """中継サービスの周回ごとに呼ぶ。この PC のログインが更新されていたら、サーバーへ渡し直す。"""
    if not lend_enabled(remote_conf()):
        return
    for prov in ("claude", "codex"):
        st = _LEND.setdefault(prov, {"token": None, "sent": 0.0, "checked": 0.0})
        if now() - st["checked"] < LEND_CHECK:
            continue
        st["checked"] = now()
        try:
            live = ((current_oauth() or {}).get("accessToken") if prov == "claude"
                    else ((codex_live_auth() or {}).get("tokens") or {}).get("access_token"))
        except Exception:
            continue
        if live and (live != st["token"] or now() - st["sent"] > LEND_REPEAT):
            lend_one(prov)


def lend_now(verbose: bool = False) -> None:
    """`mag connect` / `mag push` の直後に、待たずに貸す。"""
    if not lend_enabled(remote_conf()):
        return
    for prov in ("claude", "codex"):
        if lend_one(prov) == "lent" and verbose:
            email = (state().get("remote_lent") or {}).get(prov)
            print(T(f"  {prov}: this machine's sign-in ({email}) is lent to the server while it stays signed in here"
                    f" — `mag login {prov} NAME` gives the server a sign-in of its own",
                    f"  {prov}: この PC のログイン（{email}）をサーバーに貸しています（この PC がログインを保っている間だけ有効）"
                    f" — `mag login {prov} 名前` でサーバーに自前のログインを持たせられます"))


def lend_take_back() -> None:
    """切断するとき、貸していたログインをサーバーの台帳から外す。"""
    for prov, email in ((state().get("remote_lent") or {}).items()):
        with contextlib.suppress(OSError, EOFError, ValueError):
            remote_link().request("POST", SERVER_PREFIX + "/cli", {"argv": ["_register"], "stdin": json.dumps(
                {"provider": prov, "unlend": True, "ident": {"email": email}})}, timeout=15.0)
    _LEND.clear()


def lend_register(prov: str, alias: str, cred: dict, ident: dict, host: str) -> int:
    """（サーバー側）クライアントのログインを借りる。自前のログインがあるアカウントには触らない。"""
    accs = accounts()
    slug = slug_for(prov, ident["email"])
    hit = next((a for a in accs if a["slug"] == slug), None)
    if hit and not hit.get("lent"):
        print("owned")
        return 0
    cred = dict(cred)
    cred.pop("refreshToken", None)             # 更新するのは貸した PC だけ。サーバーは絶対に更新しない
    if isinstance(cred.get("tokens"), dict):
        cred["tokens"] = {k: v for k, v in cred["tokens"].items() if k != "refresh_token"}
    if not hit:
        base = alias if alias and not alias_reserved_error(alias) else ident["email"].split("@")[0]
        label, n = base, 1
        while label_taken_by(label, accs) or alias_reserved_error(label):
            n += 1
            label = f"{base}-{n}"
        hit = {"slug": slug, "provider": prov, "label": label, "email": ident["email"],
               "added_at": datetime.now().isoformat(timespec="seconds")}
        accs.append(hit)
        log(f"lend: {slug} を {host} から借りました")
    store_credential(prov, slug, cred)
    refresh_entry(hit, prov, cred, ident)
    hit.update({"lent": host or "client", "lent_at": now()})
    save_accounts(accs)
    print("lent")
    return 0


def lend_withdraw(prov: str, ident: dict) -> int:
    """（サーバー側）借りていたログインを台帳から外す。自前のログインには触らない。"""
    slug = slug_for(prov, str(ident.get("email") or ""))
    hit = next((a for a in accounts() if a["slug"] == slug and a.get("lent")), None)
    if hit:
        save_accounts([a for a in accounts() if a["slug"] != slug])
        kc_delete(CODEX_MAG_SERVICE if prov == "codex" else MAG_SERVICE, slug)
        log(f"lend: {slug} を返しました")
    return 0


def cmd_connect(args) -> int:
    """この PC を magazine server に繋ぐ。会話の行き先（中継）もサーバー経由に切り替える。"""
    url = (args.url or "").strip().rstrip("/")
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("ssh", "http", "https") or not u.hostname:
        print(T("✗ the URL must be ssh://HOST, http://HOST:PORT or https://HOST",
                "✗ URL は ssh://HOST、http://HOST:PORT、https://HOST のいずれかで指定してください"), file=sys.stderr)
        return 1
    key = getattr(args, "key", None) or os.environ.get("MAGAZINE_SERVER_KEY")
    if not key and sys.stdin.isatty():
        import getpass
        key = getpass.getpass(T("server key: ", "サーバーの鍵: "))
    key = (key or "").strip()
    if not key:
        print(T("✗ the server key is required (`mag server key` on the server prints it)",
                "✗ サーバーの鍵が必要です（サーバーで `mag server key` を実行すると表示されます）"), file=sys.stderr)
        return 1
    conf = {"url": url}
    if getattr(args, "no_lend", False):
        conf["lend"] = False
    if u.scheme == "ssh":
        conf.update({"tunnel_port": int(getattr(args, "tunnel_port", None) or SERVER_TUNNEL_PORT),
                     "server_port": int(getattr(args, "server_port", None) or SERVER_DEFAULT_PORT),
                     "path": os.environ.get("PATH") or ""})
    before, before_key = state().get("remote"), kc_read(SERVER_SERVICE, "client")
    kc_write(SERVER_SERVICE, "client", {"key": key})
    with edit_state() as s:
        s["remote"] = conf
    _REMOTE_KEY[1] = None
    link = remote_link()
    info, err = None, remote_wait(link, say=True)
    if not err:
        try:
            status, _hdr, body = link.request("GET", SERVER_PREFIX + "/info")
            if status == 401:
                err = T("the server rejected the key", "サーバーが鍵を受け付けませんでした")
            elif status != 200:
                err = f"HTTP {status}"
            else:
                info = json.loads(body.decode("utf-8"))
        except (OSError, EOFError, ValueError) as e:
            err = f"{type(e).__name__}: {e}"
    if err:
        with edit_state() as s:
            if before:
                s["remote"] = before
            else:
                s.pop("remote", None)
        if before_key:
            kc_write(SERVER_SERVICE, "client", before_key)
        else:
            kc_delete(SERVER_SERVICE, "client")
        _REMOTE_KEY[1] = None
        print(T(f"✗ could not connect to {url}: {err}", f"✗ {url} に接続できません: {err}"), file=sys.stderr)
        return 1
    counts = (info or {}).get("accounts") or {}
    summary = ", ".join(f"{p} {counts[p]}" for p in ("claude", "codex", "antigravity") if counts.get(p)) \
        or T("no accounts yet", "アカウント未登録")
    print(T(f"✓ connected to {url} (magazine {(info or {}).get('magazine')}; {summary})",
            f"✓ {url} に接続しました（magazine {(info or {}).get('magazine')}; {summary}）"))
    if u.scheme == "http" and u.hostname not in ("127.0.0.1", "localhost"):
        print(T("  ⚠ Plain HTTP: prompts and the key cross the network unencrypted. Use it only on a network you trust.",
                "  ⚠ 平文の HTTP です。会話の中身と鍵が暗号化されずに流れます。信頼できる網の中だけで使ってください。"))
    if not os.path.exists(ACCOUNTS_PATH):
        save_accounts([])          # シェルのラッパーが mag を通すようにする
    rc = 0
    if IS_WINDOWS:
        print(T("  The relay is not supported on Windows yet: account commands work, conversations are not routed.",
                "  Windows では中継がまだ使えません。アカウント操作のコマンドは使えますが、会話はサーバーを通りません。"))
        return 0
    if tunnel_command(conf):
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        if e := relay_service_start():     # ssh のトンネルを中継サービスに常駐させる
            print(T(f"  ⚠ could not start the background service that keeps the ssh tunnel open: {e}",
                    f"  ⚠ ssh のトンネルを保つ常駐サービスを起動できません: {e}"), file=sys.stderr)
            rc = 1
    if current_oauth():
        rc |= relay_turn_on(operation="mag connect")
    else:
        print(T("  Claude Code: not signed in on this machine — `claude auth login`, then `mag relay on claude`.",
                "  Claude Code: この PC でログインしていません — `claude auth login` のあと `mag relay on claude`。"))
    if ((codex_live_auth() or {}).get("tokens") or {}).get("access_token"):
        rc |= codex_relay_turn_on(operation="mag connect")
    else:
        print(T("  Codex: not signed in on this machine — `codex login`, then `mag relay on codex`.",
                "  Codex: この PC でログインしていません — `codex login` のあと `mag relay on codex`。"))
    lend_now(verbose=True)
    if accounts():
        print(T(f"  This machine still holds {len(accounts())} saved account(s). `mag push` moves them to the server.",
                f"  この PC に保存済みのアカウントが {len(accounts())} 個あります。`mag push` でサーバーへ移せます。"))
    return rc


def cmd_disconnect(args) -> int:
    rem = remote_conf()
    if not rem:
        print(T("not connected to a magazine server", "magazine server には接続していません"))
        return 0
    rc = 0
    if relay_enabled() or relay_settings_installed():
        rc |= relay_turn_off(operation="mag disconnect")
    if codex_relay_enabled() or codex_config_installed():
        rc |= codex_relay_turn_off(operation="mag disconnect")
    lend_take_back()
    with edit_state() as s:
        s.pop("remote", None)
        s.pop("remote_paying", None)
        s.pop("remote_lent", None)
    kc_delete(SERVER_SERVICE, "client")
    _REMOTE_KEY[1] = None
    if own := kc_read(SERVER_SERVICE, "agy-own"):
        try:
            agy_install_auth(own)
            kc_delete(SERVER_SERVICE, "agy-own")
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            print(T(f"  ⚠ could not restore this machine's Antigravity sign-in: {e}",
                    f"  ⚠ この PC の Antigravity のログインを戻せませんでした: {e}"), file=sys.stderr)
    relay_stop_if_unused("claude", "mag disconnect")
    print(T(f"✓ disconnected from {rem['url']}. This machine uses its own sign-ins again.",
            f"✓ {rem['url']} から切断しました。この PC は自分のログインをそのまま使います。"))
    return rc


def cmd_push(args) -> int:
    """この PC の保管庫にあるアカウントを、接続中のサーバーへ移す（移したものはこの PC から消す）。"""
    if not remote_conf():
        print(T("✗ not connected — `mag connect URL` first", "✗ 未接続です。先に `mag connect URL`"), file=sys.stderr)
        return 1
    if server_enabled():
        print(T("✗ this machine is the server; its accounts are already there",
                "✗ この PC がサーバーです。アカウントはすでにサーバーにあります"), file=sys.stderr)
        return 1
    targets = []
    for name in getattr(args, "aliases", None) or []:
        acct, err = resolve_account(name)
        if not acct:
            print(f"✗ {err}", file=sys.stderr)
            return 1
        targets.append(acct)
    targets = targets or accounts()
    if not targets:
        print(T("nothing to move: no accounts are saved on this machine",
                "移すものがありません（この PC に保存されたアカウントはありません）"))
        return 0
    # 保管庫を今のログインに追従させてから比べる（古い写しを「別のログイン」と見誤らないように）
    sync_live_credentials()
    codex_sync_live()
    live = {"claude": (current_oauth() or {}).get("refreshToken"),
            "codex": ((codex_live_auth() or {}).get("tokens") or {}).get("refresh_token")}
    plan, rc = [], 0
    for a in targets:
        prov = provider_of(a)
        cred = {"codex": codex_stored_auth, "antigravity": agy_stored_auth}.get(prov, stored_oauth)(a["slug"])
        mine = (cred or {}).get("refreshToken") if prov == "claude" else ((cred or {}).get("tokens") or {}).get("refresh_token")
        if not cred:
            print(T(f"  - {describe(a)}: skipped (no stored credential)", f"  - {describe(a)}: 対象外（認証情報なし）"))
        elif prov != "antigravity" and mine and mine == live.get(prov):
            # この PC のアプリが使っているログインそのもの。渡すと、サーバーが更新した時点でここが切れる
            if lend_enabled(remote_conf()):
                print(T(f"  - {describe(a)}: stays here (this machine is signed in with it); the server borrows it"
                        f" while this machine keeps it signed in",
                        f"  - {describe(a)}: この PC に残します（この PC がログインに使用中）。"
                        f"この PC がログインを保っている間、サーバーが借りて使います"))
            else:
                print(T(f"  - {describe(a)}: stays here (this machine is signed in with it) — "
                        f"`mag login {prov} {display(a)}` gives the server its own sign-in",
                        f"  - {describe(a)}: この PC に残します（この PC がこのログインを使用中）— "
                        f"`mag login {prov} {display(a)}` でサーバー用に別途ログインしてください"))
        else:
            plan.append((a, prov, cred))
    if not plan:
        lend_now(verbose=True)
        return 0
    print(T(f"Moving {len(plan)} account(s) to {remote_conf()['url']}: " + ", ".join(display(a) for a, _p, _c in plan),
            f"{len(plan)} 個のアカウントを {remote_conf()['url']} へ移します: " + ", ".join(display(a) for a, _p, _c in plan)))
    print(T("  They are removed from this machine: from now on only the server renews their sign-ins.",
            "  移したアカウントはこの PC から消えます。以後、ログインの更新はサーバーだけが行います。"))
    if not getattr(args, "yes", False) and not confirm(T("Continue?", "続けますか?")):
        print(T("cancelled (use --yes to skip this question)", "中止しました（確認を省くなら --yes）"))
        return 1
    for a, prov, cred in plan:
        ident = {"email": a.get("email"), "plan": a.get("plan"), "account_id": a.get("account_id"),
                 "auth_method": a.get("auth_method")}
        if remote_cli(["_register"], stdin=json.dumps(
                {"provider": prov, "alias": display(a), "cred": cred, "ident": ident})) != 0:
            print(T(f"  ✗ {display(a)}: not moved (kept on this machine)", f"  ✗ {display(a)}: 移せませんでした（この PC に残しています）"),
                  file=sys.stderr)
            rc = 1
            continue
        kc_delete({"codex": CODEX_MAG_SERVICE, "antigravity": AGY_MAG_SERVICE}.get(prov, MAG_SERVICE), a["slug"])
        save_accounts([x for x in accounts() if x["slug"] != a["slug"]])
        log(f"push: {a['slug']} をサーバーへ移しました")
    lend_now(verbose=True)
    return rc


def remote_auto(prov: str) -> int:
    """起動前フック（サーバー利用時）。枠はサーバーが選ぶので、この PC の準備だけ確かめる。"""
    if prov == "antigravity":
        return remote_agy_sync()
    if (relay_enabled if prov == "claude" else codex_relay_enabled)():
        relay_prepare_switch(prov, operation="mag auto")     # 待ち受けや設定が外れていたら直す
    return 0


def remote_agy_sync() -> int:
    """agy を起動する前に、サーバーが選んだアカウントのログインをキーチェーンへ入れる。"""
    if not use_keychain():
        return 0
    link = remote_link()
    try:
        if not remote_health(link, 1.5) and remote_wait(link, 8.0):
            return 0               # 届かない: 今のログインのまま起動する
        status, _hdr, body = link.request("POST", SERVER_PREFIX + "/agy",
                                          {"action": "credential", "model": agy_active_model()}, timeout=8.0)
        got = json.loads(body.decode("utf-8")) if status == 200 else None
    except (OSError, EOFError, ValueError):
        return 0
    if not isinstance(got, dict) or not agy_refresh_token(got.get("cred")):
        return 0
    live = agy_live_auth()
    if agy_refresh_token(live) != agy_refresh_token(got["cred"]):
        if agy_refresh_token(live) and not kc_read(SERVER_SERVICE, "agy-own"):
            kc_write(SERVER_SERVICE, "agy-own", live)      # 切断したときに戻す、この PC 自身のログイン
        try:
            agy_install_auth(got["cred"])
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            print(T(f"[magazine] agy: could not switch to {got.get('label')}: {e}",
                    f"[magazine] agy: {got.get('label')} に切り替えられません: {e}"), file=sys.stderr)
            return 0
        print(T(f"[magazine] agy: {got.get('label')}", f"[magazine] agy: {got.get('label')}"))
    with edit_state() as s:
        rp = s.setdefault("remote_paying", {}).setdefault("antigravity", {})
        last = float((rp.get("") or {}).get("reported") or 0)
        due = now() - last > 300
        rp[""] = {"label": got.get("label"), "slug": got.get("slug"), "at": now(),
                  "reported": now() if due else last}
    if due:
        # 残量を測れるのは、そのアカウントでログインしている PC だけ。測ってサーバーへ伝える
        with contextlib.suppress(OSError):
            subprocess.Popen([sys.executable, os.path.realpath(__file__), "_agy-report"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    return 0


def remote_agy_report() -> int:
    """（内部）agy の残量を測り、サーバーへ伝える。"""
    slug = (((state().get("remote_paying") or {}).get("antigravity") or {}).get("") or {}).get("slug")
    if not remote_conf() or not slug:
        return 0
    u = agy_fetch_usage()
    if not u.get("windows"):
        return 0
    try:
        remote_link().request("POST", SERVER_PREFIX + "/agy",
                              {"action": "usage", "slug": slug, "windows": u["windows"], "ts": u.get("ts")},
                              timeout=10.0)
    except (OSError, EOFError, ValueError):
        return 1
    return 0


def cmd_watch(args) -> int:
    cfg = config()
    th = args.threshold if args.threshold is not None else cfg["hotswap_threshold"]
    interval = args.interval
    print(f"👁 watch 開始: 閾値 {th}% / {interval}s ごと / ログ {LOG_PATH}")
    log(f"watch start (threshold={th}, interval={interval})")
    mark_watch_alive(started=True)
    last_api = 0.0
    last_agy = 0.0
    agy_thread = None
    while True:
        try:
            mark_watch_alive()
            if server_enabled() or remote_conf():
                # 枠の選択は magazine server がリクエストごとに行う。ここでは何も切り替えない。
                time.sleep(interval)
                continue
            clear_expired_cooldowns()
            reconcile_current()   # 手動 login で外から差し替えられていても追従する
            cur = get_current("claude")
            swapped = False

            # 1) statusLine 経由のリアルタイム値（稼働中セッションがある間は最速）
            lv = live_worst()
            if lv and lv["pct"] >= usage_threshold(cur, th) and has_spare(cur):
                label = {"five_hour": "5h", "seven_day": "7d"}[lv["kind"]]
                swapped = hotswap(lv["kind"], f"{label} {lv['pct']:.0f}%", lv.get("resets_at"))

            # 1.5) 次弾の事前ウォームアップ（現用の使用率が閾値を超えたら軽く1回検証）
            #      Keychain の現用スロットには触れないので稼働中セッションに影響しない
            if not swapped and cur:
                peak = live_peak_pct()
                if peak is not None and peak >= cfg["warm_threshold"]:
                    target, _ = next_slug(cur, probe_all=False)
                    if target and target != cur and not already_warmed(target):
                        ok, msg = warm_account(target)
                        mark_warmed(target, ok, msg)
                        label = (find_account(target) or {}).get("label", target)
                        if ok:
                            log(f"warm: {target} OK (peak={peak:.0f}%)")
                        else:
                            log(f"warm: {target} NG: {msg}")
                            notify("🔫 claude-magazine", f"⚠ 次弾 {label} の事前検証に失敗: {msg[:60]}")

            # 1.7) Codex 側の監視。セッション JSONL に書かれた rate_limits を読む。
            #      do_load は共有サーバーへ認証を同期する常駐処理も起動する。
            #      送信済みのリクエストはそのまま完了し、以降のリクエストで新しい認証を使う。
            cur_cx = get_current("codex")
            if cur_cx and accounts_of("codex"):
                since = (state().get("last_switch_by") or {}).get("codex")
                cw = codex_worst(only_after=since)
                if cw and (cw["pct"] >= usage_threshold(cur_cx, th, "codex")
                           or (cw.get("reached") and not manually_selected(cur_cx, "codex"))):
                    if has_spare(cur_cx, "codex"):
                        set_cooldown(cur_cx,
                                     "seven_day" if cw["window_minutes"] >= 10080 else "five_hour",
                                     cw.get("resets_at"))
                        nxt, _r = next_slug(cur_cx, probe_all=False, provider="codex")
                        if nxt and do_load(nxt, f"codex {cw['label']} {cw['pct']:.0f}%"):
                            lbl = (find_account(nxt) or {}).get("label", nxt)
                            log(f"hotswap[codex]: {cur_cx} → {nxt} ({cw['label']} {cw['pct']:.0f}%)")
                            notify("🔫 claude-magazine",
                                   f"Codex {cw['label']} {cw['pct']:.0f}% → {lbl} に装填"
                                   + ("（共有サーバーへ認証を同期）"
                                      if codex_session_recently_active() else ""))

            # 1.8) Antigravity。agy の /usage は数秒かかるので usage API と同じ間隔で、
            #      監視ループを止めないよう別スレッドで見る（前回が終わっていなければ待つ）
            if (accounts_of("antigravity") and now() - last_agy > args.api_interval
                    and not (agy_thread and agy_thread.is_alive())):
                last_agy = now()
                agy_thread = threading.Thread(target=_agy_watch_safe, args=(th,), daemon=True)
                agy_thread.start()

            # 2) usage API（低頻度の裏取り。429 ならその時点で上限確定）
            if not swapped and now() - last_api > args.api_interval:
                last_api = now()
                # 2.0) 予備で動いている間にメインが空いたら戻す（Artifact などを散らさない）
                main, _why = main_ready("claude")
                if main and do_load(main, "return to main"):
                    log(f"return to main: {cur} → {main}")
                    notify("🔫 claude-magazine", f"メインの {label_of(main)} に戻しました")
                    cur, swapped = main, True
                # Codex は残量 API を使わず、上限の記録だけで判断する。
                # 戻せなかった（認証切れなど）場合に毎周回やり直さないよう、この間隔で見る。
                cx_main, _why = main_ready("codex", probe_main=False)
                if cx_main and do_load(cx_main, "return to main"):
                    log(f"return to main[codex]: → {cx_main}")
                    notify("🔫 claude-magazine", f"Codex をメインの {label_of(cx_main)} に戻しました")
                if cur and not swapped:
                    p = probe(cur)
                    if not p["ok"]:
                        # 残量が読めないだけでは切り替えない（使用量API側の絞りと区別できないため）。
                        # 実際の上限は statusLine の rate_limits と出力の実ヒット検知で捕まえる。
                        log(f"watch: {cur} の残量取得に失敗 ({p.get('error')}) — 切替はしない")
                    else:
                        for k in ("five_hour", "seven_day"):
                            pct = (p.get(k) or {}).get("pct")
                            if pct is not None and pct >= usage_threshold(cur, th) and has_spare(cur):
                                label = {"five_hour": "5h", "seven_day": "7d"}[k]
                                hotswap(k, f"{label} {pct:.0f}%", (p.get(k) or {}).get("resets_at"))
                                break

            # 上限が近いほど短い間隔で見る（枠を超えて課金域に入らないため）
            pct_now = live_peak_pct() or 0.0
            nap = interval
            for edge, sec in cfg.get("poll_schedule") or []:
                if pct_now >= edge:
                    nap = min(interval, sec) if interval < 20 else sec
                    break
            time.sleep(nap)
        except KeyboardInterrupt:
            print("\n👁 watch 停止")
            return 0
        except Exception as e:
            log(f"watch error: {e}")
            time.sleep(interval)


WATCH_HEARTBEAT = 60.0    # state に生存を書き込む間隔（秒）


def mark_watch_alive(started: bool = False) -> None:
    """常駐監視が「どの版で」「いつまで」動いていたかを残す。

    mag.py を更新しても常駐を再起動するまで古い版が動き続ける。
    後から気づけるよう、動いている版のタイムスタンプを置いておく。
    """
    with edit_state() as s:
        w = s.get("watch") or {}
        if not started and now() - float(w.get("at") or 0) < WATCH_HEARTBEAT:
            return
        path = os.path.abspath(__file__)
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            mtime = None
        s["watch"] = {
            "pid": os.getpid(), "at": now(), "script": path, "script_mtime": mtime,
            "version": VERSION,
            "started_at": now() if started else (w.get("started_at") or now()),
        }


def watch_restart_hint() -> str:
    if IS_MAC:
        return f"launchctl kickstart -k gui/{os.getuid()}/com.claude-magazine.watch"
    if IS_WINDOWS:
        return "schtasks /end /tn magazine-watch && schtasks /run /tn magazine-watch"
    return "systemctl --user restart magazine-watch"


def watch_version_state() -> tuple[bool, str]:
    """常駐が今のファイルと同じ版で動いているか (揃っている?, 説明)。"""
    w = state().get("watch") or {}
    if not w.get("at"):
        return True, T("version unknown (restart once to start reporting)",
                       "版は不明（一度再起動すると分かるようになります）")
    age = now() - float(w["at"])
    if age > 10 * 60:
        return False, T(f"last heartbeat {int(age // 60)} min ago — it may be dead",
                        f"最後の生存確認が {int(age // 60)} 分前 — 落ちている可能性")
    path = w.get("script") or os.path.abspath(__file__)
    try:
        disk = os.stat(path).st_mtime
    except OSError:
        return True, T("running", "稼働中")
    if w.get("script_mtime") and abs(disk - float(w["script_mtime"])) > 1:
        return False, T(f"running an older copy (loaded {fmt_when(float(w['script_mtime']))})"
                        f" — restart it: {watch_restart_hint()}",
                        f"読み込んだのは {datetime.fromtimestamp(float(w['script_mtime'])):%m/%d %H:%M} 版 —"
                        f" 再起動してください: {watch_restart_hint()}")
    return True, T("running the current version", "現在の版で稼働中")


def watch_daemon_state() -> str:
    """常駐監視が動いているか。見え方は OS ごとに違う。"""
    try:
        if IS_MAC:
            r = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/com.magazine.watch"],
                capture_output=True, text=True, timeout=15)
            if "state = running" in r.stdout:
                return T("running", "稼働中")
            r = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/com.claude-magazine.watch"],
                capture_output=True, text=True, timeout=15)
            if "state = running" in r.stdout:
                return T("running", "稼働中")
            return T("not running (re-run install.sh to enable)",
                     "停止中（install.sh を再実行すると入ります）")
        if IS_WINDOWS:
            r = subprocess.run(["schtasks", "/query", "/tn", "magazine-watch"],
                               capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                return (T("registered and running", "登録済み・実行中")
                        if "Running" in r.stdout or "実行中" in r.stdout
                        else T("registered", "登録済み"))
            return T("not registered (windows\\register-task.ps1)",
                     "未登録（windows\\register-task.ps1 で登録）")
        r = subprocess.run(["systemctl", "--user", "is-active", "magazine-watch"],
                           capture_output=True, text=True, timeout=15)
        if r.stdout.strip() == "active":
            return T("running", "稼働中")
        return T("not running (systemctl --user enable --now magazine-watch)",
                 "停止中（systemctl --user enable --now magazine-watch）")
    except (OSError, subprocess.SubprocessError):
        return T("unknown", "不明")


def cmd_doctor(args) -> int:
    ok = True
    print(T("-- magazine doctor --", "-- magazine doctor --"))
    if server_enabled():
        host, port = server_addr()
        up = server_listening()
        print(T(f"magazine server    : on — {host}:{port} {'listening' if up else 'NOT listening (`mag server status`)'}",
                f"magazine server    : ON — {host}:{port} {'待ち受け中' if up else '待ち受けなし（`mag server status`）'}"))
        ok &= up
    if rem := remote_conf():
        up = remote_health(remote_link())
        print(T(f"connected to       : {rem['url']} — {'reachable' if up else 'NOT reachable (requests use this machine’s own sign-in)'}",
                f"接続先サーバー     : {rem['url']} — {'到達可' if up else '届きません（この PC のログインの枠で送信します）'}"))
        ok &= up
    cur = current_oauth()
    where = (f"keychain {live_service()}/{LIVE_ACCOUNT}" if use_keychain()
             else claude_creds_file())
    print(T(f"live credential    : {'OK' if cur else 'not found'}  ({where})",
            f"現用の認証情報     : {'OK' if cur else '見つからない'}  ({where})"))
    ok &= bool(cur)
    for prov, title in ((("claude", T("Claude accounts", "Claude アカウント")),
                     ("codex", T("Codex accounts", "Codex アカウント")),
                     ("antigravity", T("Antigravity accounts", "Antigravity アカウント")))):
        accs = accounts_of(prov)
        if not accs:
            continue
        print(T(f"{title:<18} : {len(accs)}", f"{title:<18} : {len(accs)} 個"))
        for a in accs:
            has = {"codex": codex_stored_auth, "antigravity": agy_stored_auth}.get(
                prov, stored_oauth)(a["slug"]) is not None
            mark = "OK" if has else T("credential missing", "認証情報なし")
            print(f"  - {describe(a):<40} {mark}")
            ok &= has
    dups = {}
    for a in accounts():
        dups.setdefault((a.get("label") or "").strip().lower(), []).append(a)
    for group in (g for g in dups.values() if len(g) > 1):
        ok = False
        print(T(f"⚠ duplicate alias '{display(group[0])}' — give each a unique name:",
                f"⚠ alias '{display(group[0])}' が重複しています — それぞれ別名にしてください:"))
        for a in group:
            print(f"    mag rename {a['slug']} <new-alias>    # {a.get('email', '?')} / {provider_of(a)}")
    # `claude auth status` はプロフィールをキャッシュしており Keychain の差し替えに
    # 追従しない（別アカウントを表示し続ける）。実際に入っている弾は
    # refreshToken の一致で判定する。
    reconcile_current()
    live_rt = (current_oauth() or {}).get("refreshToken")
    real = next((a for a in accounts_of("claude")
                 if (stored_oauth(a["slug"]) or {}).get("refreshToken") == live_rt), None)
    name = real.get("label") if real else T("an unregistered account", "未登録のアカウント")
    print(T(f"active Claude acct : {describe(real) if real else name}",
            f"実際の Claude 現用 : {describe(real) if real else name}"))
    if relay_enabled() and remote_conf():
        listening, wired = relay_listening(), relay_settings_installed()
        print(T(f"relay              : on — listening {'OK' if listening else 'NO'}, settings {'OK' if wired else 'missing (`mag relay on`)'}",
                f"中継               : ON — 待ち受け {'OK' if listening else 'なし'}、設定 {'OK' if wired else 'なし（`mag relay on`）'}"))
        ok &= listening and wired
    elif relay_enabled():
        main = main_slug("claude")
        listening, wired = relay_listening(), relay_settings_installed()
        print(T(f"relay              : on — login {label_of(main)}, usage {label_of(get_current('claude'))}",
                f"中継               : ON — ログイン {label_of(main)}、利用枠 {label_of(get_current('claude'))}"))
        print(T(f"  listening        : {'OK' if listening else 'NO — Claude Code cannot connect (is mag watch running?)'}",
                f"  待ち受け         : {'OK' if listening else 'なし — Claude Code が接続できません（mag watch は動いていますか）'}"))
        print(T(f"  settings env     : {'OK' if wired else 'missing — run `mag relay on`'}",
                f"  設定の env       : {'OK' if wired else 'なし — `mag relay on` を再実行'}"))
        if real and main and real["slug"] != main:
            print(T("  ⚠ Claude Code is not signed in to the main account — run `mag relay on` again",
                    "  ⚠ Claude Code のログインがメインではありません — `mag relay on` を再実行"))
        ok &= listening and wired and bool(real and real["slug"] == main)
    st = auth_status()
    if real and st.get("email") and st["email"] != real.get("email"):
        print(f"  ※ `claude auth status` は {st['email']} と表示しますが、"
              f"これはキャッシュで実態は上記です")
    if accounts_of("codex"):
        cauth = codex_live_auth()
        ident = codex_identity(cauth) if cauth else {}
        print(T(f"codex account      : {ident.get('email') or 'not signed in'} ({ident.get('plan') or '?'})",
                f"codex アカウント   : {ident.get('email') or '未ログイン'} ({ident.get('plan') or '?'})"))
        if codex_relay_enabled() and not remote_conf():
            cmain = main_slug("codex")
            listening, wired = codex_relay_listening(), codex_config_installed()
            signed_main = bool(cmain and codex_account_id(cauth) == codex_account_id(codex_stored_auth(cmain)))
            print(T(f"codex relay        : on — login {label_of(cmain)}, usage {label_of(get_current('codex'))}",
                    f"Codex の中継       : ON — ログイン {label_of(cmain)}、利用枠 {label_of(get_current('codex'))}"))
            print(T(f"  listening        : {'OK' if listening else 'NO — Codex cannot connect (is mag watch running?)'}",
                    f"  待ち受け         : {'OK' if listening else 'なし — Codex が接続できません（mag watch は動いていますか）'}"))
            print(T(f"  config.toml      : {'OK' if wired else 'missing — run `mag relay on codex`'}",
                    f"  config.toml      : {'OK' if wired else 'なし — `mag relay on codex` を再実行'}"))
            if not signed_main:
                print(T("  ⚠ Codex is not signed in to the main account — run `mag relay on codex` again",
                        "  ⚠ Codex のログインがメインではありません — `mag relay on codex` を再実行"))
            ok &= listening and wired and signed_main
    hooked = False
    for fn in ("statusline-command.sh", "statusline-command.cmd"):
        p_ = os.path.join(claude_config_dir(), fn)
        if os.path.exists(p_):
            with open(p_, errors="replace", encoding="utf-8") as f:
                body = f.read()
            # 実体を直接指すことも、PATH 上の mag（symlink）を指すこともある
            hooked = hooked or ("statusline" in body and re.search(r"\bmag(\.py)?\b", body) is not None)
    print(T(f"statusLine hook    : {'OK' if hooked else 'not wired (mag install-statusline)'}",
            f"statusLine 連携    : {'OK' if hooked else '未接続（mag install-statusline で接続）'}"))
    print(T(f"watch daemon       : {watch_daemon_state()}",
            f"watch 常駐         : {watch_daemon_state()}"))
    fresh, why = watch_version_state()
    print(T(f"watch version      : {why}", f"watch の版         : {why}"))
    ok &= fresh
    # 現用スロットは本体も同時に書き換える。同じロックを取れているかを見せる。
    lock = storage_lock_path()
    holder = ""
    if os.path.isdir(lock):
        try:
            holder = T(f" (held, {int(now() - os.stat(lock).st_mtime)}s)",
                       f"（保持中・{int(now() - os.stat(lock).st_mtime)}秒）")
        except OSError:
            holder = ""
    print(T(f"write lock         : {lock}{holder}",
            f"書き込みロック     : {lock}{holder}"))
    warm = state().get("warm") or {}
    if warm:
        print(T("pre-checked next   :", "次の候補の事前検証 :"))
        known = {a["slug"] for a in accounts()}
        for slug, w in warm.items():
            if slug not in known:
                continue
            mark = "OK" if w.get("ok") else f"NG ({w.get('msg', '')[:40]})"
            print(f"  - {label_of(slug):<32} {mark}")
    print(T(f"log                : {LOG_PATH}", f"ログ               : {LOG_PATH}"))
    return 0 if ok else 1


def cmd_install_statusline(args) -> int:
    """statusLine から mag を呼ぶようにする（既存設定はバックアップする）。

    走っているセッションの残量は、Claude Code が statusLine に渡す JSON に
    含まれている。ここを経由すれば追加の API コール無しで読める。
    """
    conf_dir = claude_config_dir()
    os.makedirs(conf_dir, exist_ok=True)
    settings_path = os.path.join(conf_dir, "settings.json")
    settings = read_json(settings_path, None) if os.path.exists(settings_path) else {}
    if not isinstance(settings, dict):
        print(T(f"✗ {settings_path} must contain a JSON object; left unchanged",
                f"✗ {settings_path} は JSON オブジェクトである必要があります。変更しません"), file=sys.stderr)
        return 1
    # このファイル自身の位置を使う。データ置き場（ROOT）とは別物。
    me = os.path.abspath(__file__)
    py = sys.executable or ("python" if IS_WINDOWS else "python3")

    if IS_WINDOWS:
        path = os.path.join(conf_dir, "statusline-command.cmd")
        script = f'@echo off\r\n"{py}" "{me}" statusline\r\n'
    else:
        path = os.path.join(conf_dir, "statusline-command.sh")
        script = f'#!/bin/bash\n# magazine 連携 statusLine\nexec "{py}" "{me}" statusline\n'

    if os.path.exists(path):
        bak = path + f".bak.{time.time_ns()}"
        with open(path, encoding="utf-8") as f:
            old = f.read()
        with open(bak, "w", encoding="utf-8") as f:
            f.write(old)
        print(T(f"backup: {bak}", f"バックアップ: {bak}"))

    with open(path, "w", newline="", encoding="utf-8") as f:
        f.write(script)
    if not IS_WINDOWS:
        os.chmod(path, 0o755)

    # settings.json の statusLine もこのファイルを指すようにしておく
    want = f'"{path}"' if IS_WINDOWS else f'bash "{path}"'
    previous = settings.get("statusLine")
    previous = previous if isinstance(previous, dict) else {}
    if previous.get("command") != want or previous.get("type") != "command":
        if os.path.exists(settings_path):
            backup = settings_path + f".bak.{time.time_ns()}"
            shutil.copy2(settings_path, backup)
            print(T(f"backup: {backup}", f"バックアップ: {backup}"))
        settings["statusLine"] = {**previous, "type": "command", "command": want}
        write_json(settings_path, settings)
        print(T("settings.json: statusLine updated", "settings.json の statusLine を更新"))
    print(T(f"✓ statusLine now goes through mag: {path}",
            f"✓ statusLine を mag 経由に接続: {path}"))
    return 0


# ── 更新の確認 ─────────────────────────────────────────────────────────
# どのコマンドでも、前回の確認から 24 時間以上たっていたら裏で最新リリースを見に行く。
# 結果は次の実行で知らせる（待たせない・ネットワークが無くても止まらない）。
UPDATE_REPO = "shirakawayohane/magazine"
UPDATE_URL = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
UPDATE_PATH = os.path.join(ROOT, "update.json")      # state.json とは別（watch と書き込みが競合しない）
UPDATE_INTERVAL = 24 * 3600
# 自動で呼ばれるもの・出力を機械が読むものでは知らせない（確認自体はする）
UPDATE_QUIET_COMMANDS = ("statusline", "watch", "auto", "hit")


def version_tuple(v) -> tuple:
    nums = re.findall(r"\d+", str(v or "").split("-")[0])
    return tuple(int(n) for n in nums[:3]) if nums else ()


def update_check_enabled() -> bool:
    if os.environ.get("MAGAZINE_NO_UPDATE_CHECK"):
        return False
    return bool(config().get("update_check", True))


def update_info() -> dict:
    return read_json(UPDATE_PATH, {}) or {}


def update_check_due(now_ts: float | None = None) -> bool:
    last = update_info().get("checked_at") or 0
    return (now_ts or time.time()) - last >= UPDATE_INTERVAL


def fetch_latest_release() -> None:
    """GitHub の最新リリースを見て update.json に残す（裏プロセスで動く）。"""
    info = update_info()
    info["checked_at"] = time.time()
    try:
        rel = http_json(UPDATE_URL, timeout=10) or {}
        tag = rel.get("tag_name")
        if tag and version_tuple(tag):
            info["latest"] = tag
            info["url"] = rel.get("html_url") or f"https://github.com/{UPDATE_REPO}/releases/tag/{tag}"
        info.pop("error", None)
    except Exception as e:                       # 失敗しても次の 24 時間後にまた見る
        info["error"] = type(e).__name__
    write_json(UPDATE_PATH, info)


def start_update_check() -> None:
    """確認時刻を先に記録してから、裏で取りに行く（同時に何本も走らせない）。"""
    info = update_info()
    info["checked_at"] = time.time()
    write_json(UPDATE_PATH, info)
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if IS_WINDOWS:
        kw["creationflags"] = 0x00000008 | 0x00000200      # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "_update-check"], **kw)
    except OSError as e:
        log(f"update check: 起動できません: {e}")


def available_update() -> str | None:
    latest = update_info().get("latest")
    if latest and version_tuple(latest) > version_tuple(VERSION):
        return latest
    return None


def update_instructions(tag: str) -> str:
    src = os.path.dirname(os.path.realpath(os.path.abspath(__file__)))
    if os.path.isdir(os.path.join(src, ".git")):
        installer = "windows\\install.ps1" if IS_WINDOWS else "./install.sh"
        try:
            with open(os.path.join(src, ".git", "HEAD")) as f:
                on_branch = f.read().startswith("ref:")
        except OSError:
            on_branch = False
        if on_branch:                            # 開発版の clone はブランチを進める
            return f"cd {src} && git pull --ff-only && {installer}"
        return f"cd {src} && git fetch --tags && git checkout {tag} && {installer}"
    return f"https://github.com/{UPDATE_REPO}/releases/tag/{tag}"


def maybe_check_update(cmd: str | None) -> None:
    """コマンド実行のついでに更新を確認し、新しい版があれば 1 日 1 回知らせる。"""
    if not update_check_enabled():
        return
    try:
        if update_check_due():
            start_update_check()
        tag = available_update()
        if not tag or cmd in UPDATE_QUIET_COMMANDS or not sys.stderr.isatty():
            return
        info = update_info()
        if time.time() - (info.get("notified_at") or 0) < UPDATE_INTERVAL and info.get("notified_tag") == tag:
            return
        info["notified_at"], info["notified_tag"] = time.time(), tag
        write_json(UPDATE_PATH, info)
        print(T(f"\n⬆ magazine {tag} is available (installed: {VERSION}). Update:\n  {update_instructions(tag)}\n"
                f"  Then restart the background monitor. Turn these checks off with \"update_check\": false in config.json.",
                f"\n⬆ magazine {tag} が出ています（いまは {VERSION}）。更新:\n  {update_instructions(tag)}\n"
                f"  そのあと常駐監視を再起動してください。確認を止めるには config.json に \"update_check\": false。"),
              file=sys.stderr)
    except Exception as e:                       # 更新確認でコマンド本体を失敗させない
        log(f"update check: {type(e).__name__}: {e}")


def launch_claude(argv: list[str]) -> int:
    # Auth and maintenance commands may change the login themselves.
    management = {"auth", "mcp", "plugin", "plugins", "install", "update", "upgrade",
                  "doctor", "setup-token", "agents", "project", "gateway", "ultrareview"}
    if not argv or argv[0] not in management:
        try:
            cmd_auto(argparse.Namespace(no_probe=True, provider="claude", verbose=False))
        except Exception as e:
            # Starting Claude must still work if Magazine's automatic check fails.
            print(T(f"[magazine] Could not check the account ({type(e).__name__}); starting Claude.",
                    f"[magazine] アカウント確認に失敗しました（{type(e).__name__}）。Claude は起動します。"),
                  file=sys.stderr)
    binary = find_claude_bin()
    try:
        os.execvp(binary, [binary, *argv])
    except OSError as e:
        print(T(f"✗ could not start claude: {e}", f"✗ claude を起動できません: {e}"), file=sys.stderr)
        return 127


def main() -> int:
    # Claude Code の中から実行されると、中継用の HTTPS_PROXY を引き継ぐ。
    # mag 自身の通信は中継に頼らない（中継が止まっていても診断できるように）。
    for key in ("HTTPS_PROXY", "https_proxy"):
        if os.environ.get(key) == relay_url():
            os.environ.pop(key)
    if sys.argv[1:2] == ["_claude-launch"]:
        # The wrapper's process inherits the old proxy from its parent. Exec
        # with the cleaned environment; Claude can load current relay settings.
        return launch_claude(sys.argv[2:])
    if sys.argv[1:] == ["_codex-restart-worker"]:
        return 0  # Retired worker invocation; never restart a provider process.
    if sys.argv[1:] == ["_codex-auth-worker"]:
        return cmd_codex_auth_worker(None)
    if sys.argv[1:] == ["_update-check"]:
        fetch_latest_release()
        return 0
    if sys.argv[1:] == ["_register"]:
        with file_lock(ACCOUNTS_PATH + ".lock"):
            return cmd_register_stdin()
    if sys.argv[1:] == ["_agy-report"]:
        return remote_agy_report()
    p = argparse.ArgumentParser(
        prog="mag",
        description=T("Pool your Claude Code / Codex subscriptions and switch when one runs out",
                      "Claude Code / Codex のサブスクをまとめ、上限に達したら次に切り替える"),
        epilog=T("""Common flow:
  mag limits                     usage for every account
  mag next                       switch to the next account
  mag use sub                    switch to one by alias (a unique prefix is enough)
  mag rename sub work            change an alias
  mag stalled                    find sessions stopped by a limit
  mag resume <session-id>        resume one (an interrupted workflow continues)

Registering (the alias is what you type from then on):
  mag login claude sub           sign in to another account; the active one is untouched
  mag login codex codex-sub
  claude auth login  ->  mag add main          register the account you are already signed in to
  codex login        ->  mag add codex-main --provider codex
  signed in again?   ->  mag update main
""", """よく使う流れ:
  mag limits                     全アカウントの残量を一覧
  mag next                       次のアカウントに切り替え
  mag use sub                    alias で切り替え（一意に決まる先頭数文字で可）
  mag rename sub work            alias を変更
  mag stalled                    上限で止まったセッションを探す
  mag resume <session-id>        再開（中断した workflow は続きから）

登録（alias が以後打つ名前になる）:
  mag login claude sub           別アカウントでログインして登録（使用中の認証はそのまま）
  mag login codex codex-sub
  claude auth login  ->  mag add main          今ログイン中のアカウントを登録
  codex login        ->  mag add codex-main --provider codex
  ログインし直した   ->  mag update main
"""),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"magazine {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    a = sub.add_parser("add", help=T("register the account you are signed in to now, under an alias","現在ログイン中のアカウントを alias を付けて登録"))
    a.add_argument("alias", metavar="ALIAS",
                   help=T("short unique name you will type to switch", "切り替え時に打つ短い一意な名前"))
    a.add_argument("--provider", choices=["claude", "codex", "antigravity"], default="claude",
                   help=T("codex registers a ChatGPT (codex CLI) account; antigravity an Antigravity CLI (agy) account",
                          "codex で ChatGPT (codex CLI)、antigravity で Antigravity CLI (agy) 側に登録"))
    a.set_defaults(func=cmd_add)

    a = sub.add_parser("login", help=T("sign in to another account without touching the active one, and register it",
                                       "使用中の認証に触れずに別アカウントでログインし、登録する"))
    a.add_argument("provider", choices=["claude", "codex", "antigravity"])
    a.add_argument("alias", metavar="ALIAS", help=T("alias for the account (an existing alias for the same provider re-stores that account's credentials)",
                                                    "このアカウントの alias（同じ provider の登録済み alias なら認証の入れ直し）"))
    a.add_argument("--token", action="store_true",
                   help=T("Claude only: attach a long-lived token from `claude setup-token` (read from the prompt or stdin) to a registered account; it lasts a year instead of about a month",
                          "Claude のみ: `claude setup-token` で発行した長期トークン（入力欄か標準入力から読む）を登録済みのアカウントに付ける。約 1 か月ではなく 1 年もつ"))
    a.add_argument("--email", metavar="EMAIL",
                   help=T("with --token: register a new account with the token alone (no browser sign-in); the token cannot tell its email, so give it here",
                          "--token と一緒に: まだ登録していないアカウントを、トークンだけで登録する（ブラウザでのログインなし）。トークンからはメールアドレスを読めないので、ここで渡す"))
    a.set_defaults(func=cmd_login)

    a = sub.add_parser("update", help=T("re-store a registered account's credentials from the current sign-in",
                                        "登録済みアカウントの認証情報を今のログインで入れ直す"))
    a.add_argument("alias", metavar="ALIAS"); a.set_defaults(func=cmd_update)


    a = sub.add_parser("remove", aliases=["rm"], help=T("remove an account","アカウントを削除"))
    a.add_argument("name", metavar="ALIAS"); a.set_defaults(func=cmd_remove)

    a = sub.add_parser("rename", aliases=["mv"], help=T("change an account's alias","アカウントの alias を変更"))
    a.add_argument("name", metavar="ALIAS"); a.add_argument("new_name", metavar="NEW_ALIAS")
    a.set_defaults(func=cmd_rename)

    a = sub.add_parser("main", help=T("set the account that Artifacts and other saved work stay on"
                                      " (Claude Code stays signed in to it; only usage switches)",
                                      "Artifact などを集めるメインアカウントを指定"
                                      "（Claude Code のログインはメインのまま、利用枠だけ切り替え）"))
    a.add_argument("name", nargs="?", metavar="ALIAS|clear",
                   help=T("omit to show the current main account(s); `clear` unsets it (Claude: also turns the relay off)",
                          "省略すると現在のメインを表示。`clear` で解除（Claude は中継も OFF）"))
    a.add_argument("provider", nargs="?", choices=["claude", "codex"],
                   help=T("with `clear`: only this provider", "`clear` のとき: この種類だけ解除"))
    a.add_argument("--clear", choices=["claude", "codex"], help=argparse.SUPPRESS)   # 旧書式
    a.set_defaults(func=cmd_main)

    a = sub.add_parser("relay", help=T("status of the relay `mag main` turns on; `off` goes back to swapping logins",
                                       "`mag main` で ON になる中継の状態。`off` で従来のログイン入れ替えに戻す"))
    a.add_argument("action", nargs="?", choices=["on", "off", "status", "serve"])
    a.add_argument("provider", nargs="?", choices=["claude", "codex"],
                   help=T("only this one (default: both)", "片方だけ（省略時は両方）"))
    a.set_defaults(func=cmd_relay)

    a = sub.add_parser("status", aliases=["st"], help=T("per-account detail","アカウントごとの詳細"))
    a.add_argument("--quick", action="store_true", help="API を叩かず cooldown だけ表示")
    a.set_defaults(func=cmd_status)
    sub.add_parser("list", aliases=["ls"], help=T("list accounts (no usage lookup)","アカウント一覧（残量は見に行かない）")).set_defaults(
        func=cmd_status, quick=True)

    a = sub.add_parser("limits", aliases=["l"], help=T("show usage for every account at once","全アカウントの残量を一覧"))
    a.add_argument("--json", action="store_true", help=T("output JSON (for scripts)","JSON で出力（スクリプト用）"))
    a.add_argument("--refresh", action="store_true",
                   help=T("fetch current usage for all Codex accounts and the signed-in agy account (no inference request)",
                          "全 Codex アカウントと agy でログイン中のアカウントの現在の残量を取得（推論リクエストの消費なし）"))
    a.set_defaults(func=cmd_limits)

    a = sub.add_parser("load", aliases=["use"], help=T("switch to an account by alias (unique prefix ok)","alias でアカウントに切り替え（一意な先頭文字列で可）"))
    a.add_argument("--restart-codex", action="store_true",
                   help=argparse.SUPPRESS)  # Compatibility alias; authentication sync is the default.
    a.add_argument("--auto", action="store_true",
                   help=T("drop the manual choice and return to automatic selection",
                          "手動の選択を解除して自動選択に戻す"))
    a.add_argument("alias", metavar="ALIAS", nargs="?"); a.set_defaults(func=cmd_load)

    a = sub.add_parser("next", help=T("advance to the next account","次のアカウントに切り替え"))
    a.add_argument("--no-probe", action="store_true")
    a.add_argument("--provider", choices=["claude", "codex", "antigravity"], default="claude")
    a.set_defaults(func=cmd_next)

    a = sub.add_parser("auto", help=T("switch only if needed (pre-launch hook)","必要なら切り替え（起動前フック）"))
    a.add_argument("--no-probe", action="store_true",
                   help=T("decide from local state only, no network",
                          "ネットワークを使わずローカル状態だけで判断"))
    a.add_argument("--provider", choices=["claude", "codex", "antigravity"], default="claude")
    a.add_argument("-v", "--verbose", action="store_true")
    a.set_defaults(func=cmd_auto)

    a = sub.add_parser("hit", help=T("record a limit hit and move on","上限到達を記録して次へ"))
    a.add_argument("--kind", choices=["five_hour", "seven_day"])
    a.add_argument("--account", "--slug", dest="alias", metavar="ALIAS",
                   help=T("which account (default: the active one)", "対象アカウント（省略時は使用中のもの）"))
    a.set_defaults(func=cmd_hit)


    a = sub.add_parser("watch", help=T("daemon: switch before limits, without stopping sessions","常駐監視：セッションを止めずに事前切替"))
    a.add_argument("--interval", type=float, default=20.0, help="live 監視の間隔（秒）")
    a.add_argument("--api-interval", type=float, default=300.0, help="usage API の裏取り間隔（秒）")
    a.add_argument("--threshold", type=float, default=None,
                   help=T("usage percentage to switch at (default: 97%%)", "切替する使用率（既定 97%%）"))
    a.set_defaults(func=cmd_watch)

    a = sub.add_parser("stalled", help=T("list sessions stopped by a limit","上限で止まったセッションを一覧"))
    a.add_argument("--hours", type=float, default=24.0)
    a.add_argument("--all", action="store_true", help="止まっていないセッションも含める")
    a.set_defaults(func=cmd_stalled)

    a = sub.add_parser("resume", help=T("resume a stopped session (workflow continues)","止まったセッションを再開（workflow は続きから）"))
    a.add_argument("session", help="セッション ID（先頭一致で可）")
    a.add_argument("--hours", type=float, default=72.0)
    a.add_argument("--dry-run", action="store_true", help="何をするかだけ表示")
    a.add_argument("--no-workflow", action="store_true", help="workflow 再開プロンプトを投入しない")
    a.add_argument("--prompt", help="再開時に送る最初の一言")
    a.set_defaults(func=cmd_resume)

    a = sub.add_parser("server", help=T("run this machine as a magazine server: it holds every account and picks one per request",
                                        "この PC を magazine server にする（全アカウントを持ち、リクエストごとに枠を選ぶ）"))
    a.add_argument("action", nargs="?", choices=["on", "off", "status", "run", "key"])
    a.add_argument("--bind", metavar="ADDR", help=T("address to listen on (default 127.0.0.1)", "待ち受けるアドレス（既定 127.0.0.1）"))
    a.add_argument("--port", type=int, help=T(f"port (default {SERVER_DEFAULT_PORT})", f"ポート（既定 {SERVER_DEFAULT_PORT}）"))
    a.add_argument("--rotate", action="store_true", help=T("with `key`: issue a new key", "`key` のとき: 鍵を作り直す"))
    a.add_argument("--for", dest="key_for", metavar="NAME",
                   help=T("with `key`: show (or create) a key that can only send conversations, e.g. for CI",
                          "`key` のとき: 会話を送ることだけができる鍵を表示する（無ければ作る）。CI などに渡す用"))
    a.add_argument("--revoke", metavar="NAME", help=T("with `key`: revoke a conversation-only key",
                                                      "`key` のとき: 会話専用の鍵を取り消す"))
    a.add_argument("--list", dest="list_keys", action="store_true",
                   help=T("with `key`: list conversation-only keys", "`key` のとき: 会話専用の鍵の一覧"))
    a.set_defaults(func=cmd_server)

    a = sub.add_parser("connect", help=T("use the accounts on a magazine server from this machine",
                                         "この PC から magazine server のアカウントを使う"))
    a.add_argument("url", metavar="URL", help="ssh://HOST | http://HOST:PORT | https://HOST")
    a.add_argument("--key", help=T("server key (or MAGAZINE_SERVER_KEY; prompted if omitted)",
                                   "サーバーの鍵（MAGAZINE_SERVER_KEY でも可。省略時は入力を求めます）"))
    a.add_argument("--server-port", type=int, help=T("with ssh://: the server's port on that host",
                                                     "ssh:// のとき: 接続先でサーバーが待ち受けているポート"))
    a.add_argument("--tunnel-port", type=int, help=T("with ssh://: local port for the tunnel",
                                                     "ssh:// のとき: トンネルに使うこの PC のポート"))
    a.add_argument("--no-lend", action="store_true",
                   help=T("do not lend this machine's own sign-in to the server",
                          "この PC 自身のログインをサーバーへ貸さない"))
    a.set_defaults(func=cmd_connect)
    sub.add_parser("disconnect", help=T("stop using the magazine server", "magazine server の利用をやめる")).set_defaults(func=cmd_disconnect)
    a = sub.add_parser("push", help=T("move this machine's saved accounts to the connected server",
                                      "この PC に保存したアカウントを、接続中のサーバーへ移す"))
    a.add_argument("aliases", nargs="*", metavar="ALIAS")
    a.add_argument("-y", "--yes", action="store_true")
    a.set_defaults(func=cmd_push)

    sub.add_parser("statusline", help=T("(internal) called by the statusLine hook","(内部) statusLine から呼ばれる")).set_defaults(func=cmd_statusline)
    sub.add_parser("install-statusline", help=T("wire up the statusLine hook","statusLine 連携を設定")).set_defaults(func=cmd_install_statusline)
    sub.add_parser("doctor", help=T("check the installation","インストール状態を確認")).set_defaults(func=cmd_doctor)

    args = p.parse_args()
    if args.cmd in REMOTE_FORWARD and remote_conf():
        # アカウントの台帳はサーバーにある。同じコマンドをそのままサーバーで実行して結果を表示する。
        return remote_cli(sys.argv[1:])
    try:
        if args.func in (cmd_add, cmd_login, cmd_update, cmd_remove, cmd_rename, cmd_main, cmd_push):
            with file_lock(ACCOUNTS_PATH + ".lock"):
                rc = args.func(args)
        else:
            rc = args.func(args)
    except KeyboardInterrupt:
        return 130
    maybe_check_update(args.cmd)
    return rc


if __name__ == "__main__":
    sys.exit(main())
