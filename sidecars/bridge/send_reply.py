"""CLI helper allowing Antigravity to proactively send text, images, or files back to WeChat.

When iLink's 24h `context_token` session window is expired or rate-limited (`ret=-2`),
unsent items are automatically queued in `pending_outbox` (unless `--no-queue` is passed)
and flushed by `bridge.py` as soon as the user sends `.` / `/ping` or any message in WeChat.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from config_paths import (
    DEFAULT_BASE_URL,
    DEFAULT_CDN_BASE_URL,
    count_outbox_for_peer,
    enqueue_outbox_item,
    is_throttle_active,
    load_account,
    load_state,
    locked_state,
    record_throttle,
)
from ilink_client import ILinkClient, ILinkThrottledError

THROTTLE_COOLDOWN_SEC = 1800.0


def _queue_remaining(peer_id: str, remaining: list[tuple[str, str]], reason: str) -> int:
    added = 0
    with locked_state() as st:
        for kind, val in remaining:
            _, is_new = enqueue_outbox_item(
                st,
                peer_id,
                kind,
                text=val if kind == "text" else "",
                path="" if kind == "text" else val,
                source="send_reply",
            )
            if is_new:
                added += 1
        total_pending = count_outbox_for_peer(st, peer_id)
    print(
        f"Queued {len(remaining)} item(s) for WeChat delivery ({reason}; "
        f"newly queued: {added}, pending outbox: {total_pending}). "
        "They will be sent automatically as soon as you send '.' or '/ping' (or any message) in WeChat."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Send text/image/file to bound WeChat user via iLink")
    parser.add_argument("--text", type=str, default="", help="Text message to send")
    parser.add_argument("--image", type=str, default="", help="Local image file path to send")
    parser.add_argument("--file", type=str, default="", help="Local file/document/video path to send")
    parser.add_argument("--peer", type=str, default="", help="Optional target ilink_user_id (defaults to bound user)")
    parser.add_argument(
        "--no-queue",
        action="store_true",
        help="Fail immediately instead of queueing when iLink context_token is expired or throttled",
    )
    args = parser.parse_args()

    if not any([args.text, args.image, args.file]):
        print("Error: specify at least one of --text, --image, or --file", file=sys.stderr)
        return 2

    items: list[tuple[str, str]] = []
    if args.text:
        items.append(("text", args.text))
    if args.image:
        img_path = Path(args.image).expanduser().resolve()
        if not img_path.is_file():
            print(f"Error: image not found: {img_path}", file=sys.stderr)
            return 1
        items.append(("image", str(img_path)))
    if args.file:
        file_path = Path(args.file).expanduser().resolve()
        if not file_path.is_file():
            print(f"Error: file not found: {file_path}", file=sys.stderr)
            return 1
        items.append(("file", str(file_path)))

    account = load_account()
    if not account:
        print("Error: WeChat account not logged in yet (run login.py first)", file=sys.stderr)
        return 1

    state = load_state()
    peers = state.get("peers") or {}
    peer_id = args.peer.strip() or (account.get("ilink_user_id") or "").strip()
    if not peer_id and peers:
        peer_id = next(iter(peers.keys()))

    if not peer_id:
        print(
            "Error: missing bound WeChat peer_id — please send at least one message to your ClawBot in WeChat first.",
            file=sys.stderr,
        )
        return 1

    context_token = ((peers.get(peer_id) or {}).get("context_token") or "").strip()
    if not context_token:
        if not args.no_queue:
            return _queue_remaining(peer_id, items, "missing context_token")
        print(
            "Error: missing context_token — please send at least one message to your ClawBot in WeChat first.",
            file=sys.stderr,
        )
        return 1

    client = ILinkClient(
        token=account.get("bot_token", ""),
        base_url=account.get("base_url") or DEFAULT_BASE_URL,
        cdn_base_url=account.get("cdn_base_url") or DEFAULT_CDN_BASE_URL,
        route_tag=account.get("route_tag", ""),
        use_system_proxy=bool(account.get("use_system_proxy", False)),
    )

    wait_sec = 0.0
    in_cooldown = False
    with locked_state() as st:
        now = time.time()
        if is_throttle_active(st, context_token, now):
            in_cooldown = True
        else:
            last_ts = float(st.get("last_send_ts") or 0.0)
            if now - last_ts < 1.5:
                wait_sec = 1.5 - (now - last_ts)
            st["last_send_ts"] = now + wait_sec
    if in_cooldown:
        if not args.no_queue:
            return _queue_remaining(peer_id, items, "iLink context_token expired/in cooldown")
        print("Error: iLink send is currently in rate-limit cooldown.", file=sys.stderr)
        return 1
    if wait_sec > 0:
        time.sleep(wait_sec)

    for idx, (kind, val) in enumerate(items):
        if idx > 0:
            time.sleep(1.6)
        try:
            if kind == "text":
                client.send_text(peer_id, val, context_token)
                print(f"Sent text ({len(val)} chars) to {peer_id}")
            elif kind == "image":
                p = Path(val)
                client.send_image_file(peer_id, context_token, p)
                print(f"Sent image {p.name} to {peer_id}")
            else:
                p = Path(val)
                client.send_attachment_file(peer_id, context_token, p)
                print(f"Sent file {p.name} to {peer_id}")
            with locked_state() as st:
                st["last_send_ts"] = time.time()
        except ILinkThrottledError as exc:
            with locked_state() as st:
                record_throttle(st, THROTTLE_COOLDOWN_SEC, context_token)
            if not args.no_queue:
                reason = (
                    "context_token expired (>24h inactivity)"
                    if "prepare failed" in str(exc).lower()
                    else f"iLink throttled: {exc}"
                )
                return _queue_remaining(peer_id, items[idx:], reason)
            hint = ""
            if "prepare failed" in str(exc).lower():
                hint = " (hint: context_token may be expired after >24h inactivity; send any message in WeChat to refresh it)"
            print(f"Error: throttled by iLink: {exc}{hint}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"Error sending via iLink: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
