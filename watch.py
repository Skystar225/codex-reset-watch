"""Lightweight Tibo / Codex reset watcher using codex-reset.com public API.

Zero third-party dependencies. Supports:
- Local Windows Toast notifications (default on Windows)
- Cross-platform push via environment variables:
  - TIBO_NTFY_URL        e.g. https://ntfy.sh/<secret-topic>
  - TIBO_TG_BOT_TOKEN    + TIBO_TG_CHAT_ID
  - TIBO_PUSHPLUS_TOKEN  WeChat PushPlus token
- Optional TIBO_STATE_FILE / --state-file for cloud (e.g. GitHub Actions) state persistence.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_URL = "https://codex-reset.com/api/tibo/signals"
FALLBACK_URL = "https://codex-reset.com/"
USER_AGENT = "tibo-reset-watch/1.1 (+https://codex-reset.com/)"
FAILURE_ALERT_THRESHOLD = 3
MAX_TOAST_BODY = 200
MAX_LOG_LINES = 500
BJ_TZ = dt.timezone(dt.timedelta(hours=8))
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
PS_AUMID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}"
    r"\WindowsPowerShell\v1.0\powershell.exe"
)

DEFAULT_STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "tibo-reset-watch"
LOG_FILE = DEFAULT_STATE_DIR / "watch.log"

TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]

$title = [System.Security.SecurityElement]::Escape($env:TIBO_TOAST_TITLE)
$body  = [System.Security.SecurityElement]::Escape($env:TIBO_TOAST_BODY)
$url   = [System.Security.SecurityElement]::Escape($env:TIBO_TOAST_URL)

$launchAttr = if ($url) { " activationType=`"protocol`" launch=`"$url`"" } else { "" }
$xmlText = @"
<toast$launchAttr>
  <visual>
    <binding template="ToastGeneric">
      <text>$title</text>
      <text>$body</text>
    </binding>
  </visual>
  <audio src="ms-winsoundevent:Notification.Default" />
</toast>
"@

$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($xmlText)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:TIBO_TOAST_AUMID)
$notifier.Show($toast)
"""


def resolve_state_file(override: str | None) -> Path:
    raw = override or os.environ.get("TIBO_STATE_FILE")
    if raw:
        return Path(raw)
    return DEFAULT_STATE_DIR / "state.json"


def log(msg: str) -> None:
    ts = dt.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}\n"
    try:
        DEFAULT_STATE_DIR.mkdir(parents=True, exist_ok=True)
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 200_000:
            lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines(True)
            LOG_FILE.write_text("".join(lines[-MAX_LOG_LINES:]) + line, encoding="utf-8")
        else:
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(line)
    except OSError:
        pass


def load_state(state_file: Path) -> dict:
    if state_file.exists():
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError) as e:
            log(f"state load failed, resetting: {e}")
    return {
        "initialized": False,
        "seen": {},
        "consecutive_failures": 0,
        "failure_alerted": False,
        "last_ok_at": None,
        "last_fetched_at": None,
    }


def save_state(state_file: Path, state: dict) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_suffix(state_file.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(state_file)


def http_post_json(url: str, payload: dict, timeout: int = 15) -> tuple[int, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="ignore")


def send_windows_toast(title: str, body: str, url: str = FALLBACK_URL) -> bool:
    if os.name != "nt":
        return False
    env = os.environ.copy()
    env["TIBO_TOAST_TITLE"] = title
    env["TIBO_TOAST_BODY"] = body
    env["TIBO_TOAST_URL"] = url
    env["TIBO_TOAST_AUMID"] = PS_AUMID
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", TOAST_PS],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            log(f"toast failed rc={res.returncode}: {(res.stderr or res.stdout).strip()}")
            return False
        return True
    except Exception as e:
        log(f"toast exception: {e}")
        return False


def build_ntfy_request(ntfy_url: str, title: str, body: str, click_url: str) -> tuple[str, dict]:
    parsed = urllib.parse.urlparse(ntfy_url.strip())
    topic = parsed.path.strip("/").split("/")[0] if parsed.path else ""
    if not parsed.scheme or not parsed.netloc or not topic:
        raise ValueError(f"Invalid TIBO_NTFY_URL (expected https://host/<topic>): {ntfy_url}")
    root_url = f"{parsed.scheme}://{parsed.netloc}/"
    payload = {
        "topic": topic,
        "title": title,
        "message": body,
        "click": click_url or FALLBACK_URL,
        "tags": ["bell"],
    }
    return root_url, payload


def send_ntfy(ntfy_url: str, title: str, body: str, url: str = FALLBACK_URL) -> bool:
    try:
        root_url, payload = build_ntfy_request(ntfy_url, title, body, url)
        status, _ = http_post_json(root_url, payload)
        ok = 200 <= status < 300
        if not ok:
            log(f"ntfy failed status={status}")
        return ok
    except Exception as e:
        log(f"ntfy exception: {e}")
        return False


def send_telegram(bot_token: str, chat_id: str, title: str, body: str, url: str = FALLBACK_URL) -> bool:
    try:
        api = f"https://api.telegram.org/bot{bot_token.strip()}/sendMessage"
        text = f"{title}\n{body}\n{url}" if url else f"{title}\n{body}"
        status, resp_text = http_post_json(
            api,
            {"chat_id": chat_id.strip(), "text": text, "disable_web_page_preview": False},
        )
        data = json.loads(resp_text) if resp_text else {}
        ok = 200 <= status < 300 and bool(data.get("ok"))
        if not ok:
            log(f"telegram failed status={status} resp={resp_text[:200]}")
        return ok
    except Exception as e:
        log(f"telegram exception: {e}")
        return False


def send_pushplus(token: str, title: str, body: str, url: str = FALLBACK_URL) -> bool:
    try:
        content = f"{body}\n\n原文：{url}" if url else body
        status, resp_text = http_post_json(
            "https://www.pushplus.plus/send",
            {"token": token.strip(), "title": title, "content": content, "template": "txt"},
        )
        data = json.loads(resp_text) if resp_text else {}
        ok = 200 <= status < 300 and data.get("code") == 200
        if not ok:
            log(f"pushplus failed status={status} resp={resp_text[:200]}")
        return ok
    except Exception as e:
        log(f"pushplus exception: {e}")
        return False


def notify_all(title: str, body: str, url: str = FALLBACK_URL, enable_toast: bool = True) -> dict[str, bool]:
    results: dict[str, bool] = {}

    if enable_toast and os.name == "nt":
        results["windows_toast"] = send_windows_toast(title, body, url)

    ntfy_url = os.environ.get("TIBO_NTFY_URL", "").strip()
    if ntfy_url:
        results["ntfy"] = send_ntfy(ntfy_url, title, body, url)

    tg_token = os.environ.get("TIBO_TG_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TIBO_TG_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        results["telegram"] = send_telegram(tg_token, tg_chat, title, body, url)

    pushplus_token = os.environ.get("TIBO_PUSHPLUS_TOKEN", "").strip()
    if pushplus_token:
        results["pushplus"] = send_pushplus(pushplus_token, title, body, url)

    if not results:
        log("no notification channels configured")
    return results


def fetch_signals(timeout: int = 15) -> dict:
    req = urllib.request.Request(API_URL, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def is_reset_signal(item: dict) -> bool:
    kind = str(item.get("kind") or "").lower()
    lane = str(item.get("lane") or "").lower()
    is_reply = bool(item.get("is_reply"))
    if lane == "reset_announcement" or kind == "signal":
        return True
    if kind == "candidate" and not is_reply:
        return True
    return False


def fingerprint(text: str) -> str:
    return hashlib.sha1(text.strip().encode("utf-8")).hexdigest()[:8]


def format_bj_time(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return parsed.astimezone(BJ_TZ).strftime("%m-%d %H:%M")
    except ValueError:
        return iso_str


def clean_text(text: str) -> str:
    text = re.sub(r"https://t\.co/\S+", "", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_TOAST_BODY:
        text = text[: MAX_TOAST_BODY - 1] + "…"
    return text


def label_for(item: dict) -> str:
    kind = str(item.get("kind") or "").lower()
    lane = str(item.get("lane") or "").lower()
    if lane == "reset_announcement":
        return "Tibo 重置公告"
    if kind == "signal":
        return "Tibo 重置预告"
    return "Tibo 疑似重置动态"


def build_notification(item: dict, updated: bool = False) -> tuple[str, str, str]:
    title = label_for(item) + ("（原文有更新）" if updated else "")
    bj = format_bj_time(item.get("at"))
    prefix = f"[{bj} 北京时间] " if bj else ""
    body = prefix + (clean_text(item.get("text", "")) or "点击查看详情")
    url = item.get("url") or FALLBACK_URL
    return title, body, url


def run_check(state_file: Path, dry_run: bool = False, enable_toast: bool = True) -> int:
    state = load_state(state_file)
    try:
        payload = fetch_signals()
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
        log(f"fetch failed: {e}")
        print(f"fetch failed: {e}")
        if not dry_run:
            state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
            if state["consecutive_failures"] >= FAILURE_ALERT_THRESHOLD and not state.get("failure_alerted"):
                res = notify_all(
                    "Codex 重置监控异常",
                    f"连续 {state['consecutive_failures']} 次抓取 codex-reset.com 失败：{e}",
                    FALLBACK_URL,
                    enable_toast=enable_toast,
                )
                if any(res.values()):
                    state["failure_alerted"] = True
            save_state(state_file, state)
        return 1

    items = payload.get("items") or []
    matched = [x for x in items if x.get("id") and is_reset_signal(x)]
    matched.sort(key=lambda x: x.get("at") or "")

    now_iso = dt.datetime.now(BJ_TZ).isoformat(timespec="seconds")
    seen: dict[str, str] = state.get("seen") if isinstance(state.get("seen"), dict) else {}

    if not state.get("initialized"):
        for item in matched:
            seen[str(item["id"])] = fingerprint(item.get("text") or "")
        state.update(
            {
                "initialized": True,
                "seen": seen,
                "consecutive_failures": 0,
                "failure_alerted": False,
                "last_ok_at": now_iso,
                "last_fetched_at": payload.get("fetched_at"),
            }
        )
        msg = f"baseline initialized: total={len(items)} matched={len(matched)} fetched_at={payload.get('fetched_at')}"
        log(msg)
        print(msg)
        if not dry_run:
            save_state(state_file, state)
        return 0

    if state.get("failure_alerted"):
        log("recovered after failure alert")
        if not dry_run:
            notify_all(
                "Codex 重置监控已恢复",
                "codex-reset.com 接口恢复正常，继续帮你盯 Tibo。",
                FALLBACK_URL,
                enable_toast=enable_toast,
            )

    to_notify: list[tuple[dict, bool]] = []
    for item in matched:
        item_id = str(item["id"])
        fp = fingerprint(item.get("text") or "")
        if item_id not in seen:
            to_notify.append((item, False))
        elif seen[item_id] != fp:
            to_notify.append((item, True))

    sent = 0
    for item, updated in to_notify:
        title, body, url = build_notification(item, updated=updated)
        print(f"NOTIFY: {title} | {body} | {url}")
        if dry_run:
            continue
        res = notify_all(title, body, url, enable_toast=enable_toast)
        print(f"CHANNELS: {res}")
        if any(res.values()):
            seen[str(item["id"])] = fingerprint(item.get("text") or "")
            sent += 1
        else:
            log(f"keep unsent id={item['id']} results={res}")

    state.update(
        {
            "seen": seen,
            "consecutive_failures": 0,
            "failure_alerted": False,
            "last_ok_at": now_iso,
            "last_fetched_at": payload.get("fetched_at"),
        }
    )
    if not dry_run:
        save_state(state_file, state)

    summary = f"checked total={len(items)} matched={len(matched)} pending={len(to_notify)} sent={sent} fetched_at={payload.get('fetched_at')}"
    log(summary)
    print(summary)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Watch codex-reset.com for Tibo reset alerts.")
    parser.add_argument("--test", action="store_true", help="Send a test notification to all configured channels.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and filter without notifying or saving state.")
    parser.add_argument("--show-latest", action="store_true", help="Print matched reset items currently in feed.")
    parser.add_argument("--no-toast", action="store_true", help="Disable local Windows Toast notification.")
    parser.add_argument("--state-file", help="Override path to state.json.")
    args = parser.parse_args()

    enable_toast = (not args.no_toast) and (os.environ.get("TIBO_ENABLE_TOAST", "1") != "0")
    state_file = resolve_state_file(args.state_file)

    if args.test:
        res = notify_all(
            "Tibo 重置监控测试成功",
            "已连通 codex-reset.com，之后有新重置预告会在这里弹通知（点击打开原文）。",
            FALLBACK_URL,
            enable_toast=enable_toast,
        )
        print(f"test_results={res}")
        return 0 if any(res.values()) else 1

    if args.show_latest:
        payload = fetch_signals()
        matched = [x for x in (payload.get("items") or []) if is_reset_signal(x)]
        print(f"fetched_at={payload.get('fetched_at')} matched={len(matched)}")
        for item in matched:
            title, body, url = build_notification(item)
            print(f"- {title} | {body} | {url}")
        return 0

    return run_check(state_file=state_file, dry_run=args.dry_run, enable_toast=enable_toast)


if __name__ == "__main__":
    raise SystemExit(main())
