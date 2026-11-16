"""Outbound notifications to the human (phone/desktop/chat). Never raises: a failed notification must not stop work.

policy.toml:
  [notify]
  url = "https://ntfy.sh/<your-private-topic>"   # or a Discord / Slack / generic webhook URL
  kind = "ntfy"                                   # ntfy | discord | slack | webhook
  events = ["question", "approval", "failed", "milestone", "quota"]
"""
from __future__ import annotations

import json
import os
import urllib.request


class Notifier:
    def __init__(self, policy: dict, store=None):
        n = policy.get("notify", {})
        self.url = os.environ.get("ORCH_NOTIFY_URL") or n.get("url", "")
        self.kind = n.get("kind", "webhook")
        self.events = set(n.get("events", ["question", "approval", "failed", "milestone", "quota"]))
        self.store = store
        self.sent: list[tuple[str, str, str]] = []      # for tests / dashboard

    def send(self, event: str, title: str, text: str = "", link: str = "") -> bool:
        self.sent.append((event, title, text))
        if not self.url or event not in self.events:
            return False
        body = f"{text}\n{link}".strip()
        try:
            if self.kind == "ntfy":
                req = urllib.request.Request(self.url, data=body.encode()[:4000],
                                             headers={"Title": title[:200].encode("latin-1", "replace").decode("latin-1"),
                                                      "Tags": event})
            else:
                payload = ({"content": f"**{title}**\n{body}"[:1900]} if self.kind == "discord"
                           else {"text": f"*{title}*\n{body}"[:3000]})
                req = urllib.request.Request(self.url, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
            ok = True
        except Exception as e:  # noqa: BLE001
            ok = False
            if self.store:
                self.store.event("notify_failed", None, "orchestrator", error=repr(e)[:200])
        return ok
