"""Outbound notifications: Home Assistant notify services, persistent notifications, webhook.

Nothing here raises on delivery failure: an unreachable phone must never break the cook
loop. Each channel reports a short result string instead.

Home Assistant channels
* ``notify.<service>`` for every configured service. ``mobile_app_*`` services get the
  companion-app extras: ``tag`` (a newer message with the same tag replaces the older one,
  so an alarm never stacks up on the lock screen), ``actions`` (Done / Can't right now /
  OK / Snooze buttons, answered by the ``mobile_app_notification_action`` event), alarm
  channel / priority / time-sensitive interruption level, and a tap URL that opens the
  add-on panel. Other notify services get plain title + message.
* ``persistent_notification.create`` with ``notification_id = bbq_cook_<tag>``: used as a
  fallback when no notify service is set or every one failed (``persistent="fallback"``),
  always (``"always"``) or never (``"off"``).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Optional

import httpx

from .adapters.ha import ha_call_service

log = logging.getLogger(__name__)

__all__ = ["send_webhook", "Notifier", "persistent_id"]


def persistent_id(tag: Optional[str]) -> str:
    return "bbq_cook_" + re.sub(r"[^a-z0-9_]+", "_", (tag or "message").lower()).strip("_")


async def send_webhook(url: str, payload: dict, timeout: float = 5) -> tuple[bool, str]:
    """POST ``payload`` as JSON to ``url``. Returns ``(ok, message)``; never raises."""
    if not isinstance(url, str) or not url.strip().startswith(("http://", "https://")):
        return False, "webhook URL must start with http:// or https://"
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            r = await client.post(url.strip(), json=payload)
    except httpx.HTTPError as exc:
        return False, f"webhook unreachable: {str(exc) or type(exc).__name__}"
    except Exception as exc:  # e.g. payload not JSON-serialisable
        return False, f"webhook failed: {exc}"
    if 200 <= r.status_code < 300:
        return True, f"HTTP {r.status_code}"
    return False, f"HTTP {r.status_code}"


def _svc_name(service: str) -> str:
    s = (service or "").strip()
    return s[len("notify."):] if s.startswith("notify.") else s


class Notifier:
    """Fan a notification out to every configured channel.

    ``config`` keys (all optional; a channel is used only when configured):

    * ``ha_url``, ``ha_token``: Home Assistant (the Supervisor proxy in the add-on)
    * ``ha_services``: list of notify services, e.g. ``["notify.mobile_app_my_phone"]``
      (``ha_service``: a single one, older settings)
    * ``ha_data``: dict merged into the companion-app ``data`` (priority, channel, ...)
    * ``persistent``: ``"fallback"`` | ``"always"`` | ``"off"`` (default off)
    * ``click_url``: where tapping the notification goes (the add-on's ingress panel)
    * ``webhook_url``: receives ``{"title", "message", "data", "ts"}`` as JSON
    """

    def __init__(self, config: Optional[dict] = None, timeout: float = 5.0) -> None:
        self.config: dict[str, Any] = {}
        self.timeout = timeout
        self.configure(config or {})

    def configure(self, config: dict) -> None:
        c = dict(config or {})
        svcs = list(c.get("ha_services") or [])
        if c.get("ha_service") and c["ha_service"] not in svcs:
            svcs.insert(0, c["ha_service"])
        c["ha_services"] = [s for s in (str(x).strip() for x in svcs) if s]
        self.config = c

    @property
    def ha_ready(self) -> bool:
        return bool(self.config.get("ha_url") and self.config.get("ha_token"))

    @property
    def channels(self) -> list[str]:
        c = self.config
        out = []
        if self.ha_ready and c["ha_services"]:
            out.append("ha")
        if self.ha_ready and (c.get("persistent") == "always"
                              or (c.get("persistent") == "fallback" and not c["ha_services"])):
            out.append("persistent")
        if c.get("webhook_url"):
            out.append("webhook")
        return out

    async def _call(self, domain: str, service: str, body: dict) -> tuple[bool, str]:
        c = self.config
        return await ha_call_service(c["ha_url"], c["ha_token"], domain, service, body, timeout=self.timeout)

    def _mobile_data(self, tag: Optional[str], actions: Optional[list[dict]], urgent: bool) -> dict:
        c = self.config
        d: dict[str, Any] = dict(c.get("ha_data") or {})
        if tag is None and actions is None:
            return d                 # plain message (e.g. the settings test): just the configured data
        d.setdefault("group", "bbq_cook")
        if tag:
            d["tag"] = tag
        if actions:
            d["actions"] = [{"action": a["action"], "title": a["title"]} for a in actions]
        if c.get("click_url"):
            d["url"] = c["click_url"]              # iOS
            d["clickAction"] = c["click_url"]      # Android
        # only urgent alarms ring like an alarm clock; the rest are normal notifications
        d.setdefault("channel", "alarm_stream" if urgent else "BBQ Cook")
        if urgent:
            d["push"] = {"interruption-level": "time-sensitive"}
        return d

    async def send(self, title: str, message: str, data: Optional[dict] = None, *, tag: Optional[str] = None,
                   actions: Optional[list[dict]] = None, urgent: bool = False) -> list[str]:
        """Send to every configured channel concurrently.

        Returns one ``"<channel>: ok ..."`` / ``"<channel>: failed: ..."`` string per
        channel used (empty list when nothing is configured). Never raises.
        """
        c = self.config
        jobs: list[tuple[str, Any]] = []
        if "ha" in self.channels:
            for svc in c["ha_services"]:
                name = _svc_name(svc)
                body: dict[str, Any] = {"title": title, "message": message}
                if name.startswith("mobile_app_"):
                    md = self._mobile_data(tag, actions, urgent)
                    if md:
                        body["data"] = md
                elif c.get("ha_data") and tag is None and actions is None:
                    body["data"] = dict(c["ha_data"])
                jobs.append(("ha", self._call("notify", name, body)))
        if "persistent" in self.channels:
            jobs.append(("persistent", self._call("persistent_notification", "create",
                                                  {"title": title, "message": message,
                                                   "notification_id": persistent_id(tag)})))
        if "webhook" in self.channels:
            payload = {"title": title, "message": message, "data": data or {}, "ts": time.time()}
            jobs.append(("webhook", send_webhook(c["webhook_url"], payload, timeout=self.timeout)))
        if not jobs:
            return []
        results = await asyncio.gather(*(j for _, j in jobs), return_exceptions=True)
        out = []
        ha_ok = False
        for (name, _), res in zip(jobs, results):
            if isinstance(res, BaseException):
                ok, msg = False, f"{type(res).__name__}: {res}"
            else:
                ok, msg = res
            if not ok:
                log.warning("notification via %s failed: %s", name, msg)
            ha_ok = ha_ok or (ok and name == "ha")
            out.append(f"{name}: ok ({msg})" if ok else f"{name}: failed: {msg}")
        # every notify service failed -> make sure it at least shows up in the HA sidebar
        if "ha" in self.channels and not ha_ok and c.get("persistent") == "fallback":
            ok, msg = await self._call("persistent_notification", "create",
                                       {"title": title, "message": message, "notification_id": persistent_id(tag)})
            out.append(f"persistent: ok (fallback, {msg})" if ok else f"persistent: failed: {msg}")
        return out

    async def clear(self, tag: str) -> list[str]:
        """Remove a notification everywhere (alarm acknowledged or recovered)."""
        c = self.config
        if not self.ha_ready:
            return []
        jobs = [self._call("notify", _svc_name(s), {"message": "clear_notification", "data": {"tag": tag}})
                for s in c["ha_services"] if _svc_name(s).startswith("mobile_app_")]
        if c.get("persistent") in ("fallback", "always"):
            jobs.append(self._call("persistent_notification", "dismiss", {"notification_id": persistent_id(tag)}))
        res = await asyncio.gather(*jobs, return_exceptions=True)
        return [str(r) for r in res]
