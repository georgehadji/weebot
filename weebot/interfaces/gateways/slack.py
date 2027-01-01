"""SlackAdapter — receive and respond via Slack Events API + Webhooks.

Supports both incoming webhooks (Events API) and direct message posting
via chat.postMessage. Validates HMAC signatures on incoming events.
"""

from __future__ import annotations

import hashlib
import hmac
from weebot.core.secret_compare import safe_equals
import logging
import time

import aiohttp

from weebot.application.ports.llm_port import LLMPort
from weebot.application.ports.state_repo_port import StateRepositoryPort
from weebot.interfaces.factories import run_scope
from weebot.interfaces.gateways.base import (
    ChannelCapabilities,
    GatewayAdapter,
    GatewayMessage,
    GatewayResponse,
    flow_session_id,
)

logger = logging.getLogger(__name__)


class SlackAdapter(GatewayAdapter):
    """Events API + Webhook adapter for Slack messaging."""

    name = "slack"
    # Slack text field is cut at 3000 here; this adapter sends text only.
    capabilities = ChannelCapabilities(edit=True, threads=True, max_len=3000)

    def __init__(
        self,
        signing_secret: str,
        bot_token: str,
        state_repo: StateRepositoryPort,
        llm: LLMPort,
        profile_name: str | None = None,
    ) -> None:
        super().__init__(llm_port=llm)
        self._signing_secret = signing_secret
        self._bot_token = bot_token
        self._state_repo = state_repo
        self._llm = llm
        self._profile_name = profile_name

    async def start(self) -> None:
        logger.info("SlackAdapter started (webhook-mode, no polling needed)")

    async def stop(self) -> None:
        logger.info("SlackAdapter stopped")

    def verify_signature(self, body: bytes, timestamp: str, signature: str) -> bool:
        """Validate Slack's HMAC-SHA256 signature on incoming events."""
        try:
            timestamp_age = abs(time.time() - int(timestamp))
        except (ValueError, TypeError):
            logger.warning("Slack signature timestamp malformed: %r", timestamp)
            return False
        if timestamp_age > 300:
            logger.warning("Slack signature timestamp too old")
            return False

        sig_basestring = f"v0:{timestamp}:{body.decode('utf-8', errors='replace')}"
        expected = (
            "v0="
            + hmac.new(
                self._signing_secret.encode("utf-8"), sig_basestring.encode("utf-8"), hashlib.sha256
            ).hexdigest()
        )
        return safe_equals(expected, signature)

    def parse_event(self, payload: dict) -> GatewayMessage | None:
        """Extract a GatewayMessage from a Slack Events API payload."""
        event = payload.get("event", {})

        # Only handle actual messages/mentions — ignore reactions, channel
        # changes, etc. that a workspace's event subscriptions might send.
        if event.get("type") not in ("message", "app_mention"):
            return None

        # Ignore bot-authored messages (including our own replies) to
        # prevent an infinite self-reply loop.
        if event.get("bot_id") or event.get("subtype") == "bot_message":
            return None

        text = event.get("text", "")
        channel = event.get("channel", "")
        user = event.get("user", "")

        if not text or not channel:
            return None

        return GatewayMessage(
            platform="slack",
            external_id=channel,
            text=self._strip_mentions(text),
            metadata={"user": user, "team": payload.get("team_id", ""), "ts": event.get("ts", "")},
        )

    @staticmethod
    def _strip_mentions(text: str) -> str:
        """Remove <@USER_ID> mentions from Slack text."""
        import re

        return re.sub(r"<@[A-Z0-9]+>", "", text).strip()

    async def process_event(self, payload: dict) -> str | None:
        """Process a validated Slack event and return a response."""
        msg = self.parse_event(payload)
        if msg is None:
            return None

        if not self.is_authorized("slack", msg.external_id, msg.metadata.get("user", "")):
            logger.warning(
                "Slack message rejected by gateway allowlist: channel=%s user=%s",
                msg.external_id,
                msg.metadata.get("user"),
            )
            return None

        text = await self.handle(msg)
        if text is None:
            return "Message blocked by safety check."
        reply = await self.handle_ponytail_command(text)
        if reply is not None:
            return reply

        session_id = flow_session_id("slack", msg.external_id)
        from weebot.domain.models.session import Session

        session = Session(id=session_id, user_id=f"slack-{msg.external_id}", agent_id="slack-agent")

        response = ""
        async with run_scope(
            session, llm=self._llm, state_repo=self._state_repo, profile_name=self._profile_name
        ) as flow:
            async for event in flow.run(text):
                if getattr(event, "type", "") == "message":
                    response = getattr(event, "message", "") or response

        return response or "(no response)"

    async def send_response(self, response: GatewayResponse) -> bool:
        if not response.success:
            return False
        url = "https://slack.com/api/chat.postMessage"
        headers = {"Authorization": f"Bearer {self._bot_token}"}
        payload = {"channel": response.external_id, "text": response.text[:3000]}
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    # Slack answers 200 to a refusal too; the body says whether it was posted.
                    answer = await resp.json(content_type=None) if resp.status == 200 else {}
                    if not answer.get("ok"):
                        logger.warning(
                            "Slack refused the message (HTTP %s): %s",
                            resp.status,
                            answer.get("error", "no reason given"),
                        )
                        return False
                    return True
        except Exception as exc:
            logger.warning("Slack send failed: %s", exc)
            return False
