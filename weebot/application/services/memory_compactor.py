"""Memory compaction service — reduces token bloat from large tool outputs."""

from __future__ import annotations


from weebot.domain.models.event import AgentEvent, ToolEvent, MessageEvent
from weebot.domain.models.session import Session

from .constraint_extractor import ConstraintExtractor, Constraint
from .tool_guards import SHELL_TOOLS


class MemoryCompactor:
    """Compact session events to reduce context window pressure.

    Now with constraint preservation — critical instructions (safety rules,
    negative constraints) are extracted before compaction and re-injected
    to prevent the amnesia problem documented in the MEMORY_ARTICLE.
    """

    _CONSTRAINT_MARKER = "[CONSTRAINTS]"

    def __init__(
        self,
        max_screenshot_chars: int = 5000,
        max_shell_lines: int = 50,
        shell_tail_lines: int = 20,
        preserve_constraints: bool = True,
    ):
        self.max_screenshot_chars = max_screenshot_chars
        self.max_shell_lines = max_shell_lines
        self.shell_tail_lines = shell_tail_lines
        self.preserve_constraints = preserve_constraints
        self._constraint_extractor = ConstraintExtractor() if preserve_constraints else None

    def compact_session(self, session: Session) -> Session:
        """Return a new session with compacted events.

        If constraint preservation is enabled, critical constraints are
        extracted before compaction and injected into the result.
        """
        # Extract constraints BEFORE any compaction, from USER message text only.
        # Reading str(event) over every event was actively harmful:
        #   1. str() renders the pydantic repr, which escapes newlines — so the
        #      extractor's [^\n.]+ captures swallowed whole multi-line blocks.
        #   2. The injected block's own banner contains "CRITICAL" and "DO NOT",
        #      so each pass re-matched its own previous output. Measured growth:
        #      208 chars -> 17.4 MB over 12 compactions, in the service whose job
        #      is shrinking context.
        #   3. Tool results are attacker-controlled (atomic_mail is in
        #      UNTRUSTED_OUTPUT_TOOLS), so inbound text could promote itself into
        #      a "[CRITICAL CONSTRAINTS - DO NOT VIOLATE]" header.
        # Constraints are user-issued by definition, so the filter costs nothing.
        extracted_constraints: list[Constraint] = []
        if self.preserve_constraints and self._constraint_extractor:
            user_messages = [
                e.message
                for e in session.events
                if isinstance(e, MessageEvent)
                and e.role == "user"
                and not e.message.startswith(self._CONSTRAINT_MARKER)
            ]
            # Tail cap retained as an OOM guard, but now over user turns rather
            # than all events — an early constraint no longer falls out of the
            # window just because tool output pushed the event count past 200.
            all_event_text = "\n".join(user_messages[-200:])
            extracted_constraints = self._constraint_extractor.extract(all_event_text)

        # Perform compaction
        compacted: list[AgentEvent] = []
        for event in session.events:
            compacted.append(self._compact_event(event))
        compacted = self._deduplicate_repeated_tool_results(compacted)

        # Create compacted session — replace_events() rebuilds _memory_index for
        # the new (possibly shrunk/reordered) event list; a plain model_copy()
        # carries the old index by identity and get_last_plan() reads stale
        # positions into it, raising IndexError.
        compacted_session = session.replace_events(compacted)

        # Re-inject constraints if any were found
        if extracted_constraints:
            constraint_text = self._constraint_extractor.format_constraints(extracted_constraints)
            compacted_session = self._inject_constraints(compacted_session, constraint_text)

        return compacted_session

    def _compact_event(self, event: AgentEvent) -> AgentEvent:
        if isinstance(event, ToolEvent):
            return self._compact_tool_event(event)
        return event

    def _deduplicate_repeated_tool_results(self, events: list[AgentEvent]) -> list[AgentEvent]:
        """Replace consecutive identical tool results with a count marker."""
        if not events:
            return events

        deduped: list[AgentEvent] = []
        prev_key: tuple | None = None
        run_count = 0

        for event in events:
            if isinstance(event, ToolEvent):
                key = (event.tool_name, event.function_args, event.result)
                if key == prev_key and prev_key is not None:
                    run_count += 1
                    continue
                if run_count > 1 and prev_key is not None:
                    # Replace the last inserted identical event with a marker
                    last = deduped[-1]
                    if isinstance(last, ToolEvent):
                        deduped[-1] = last.model_copy(
                            update={"result": f"[Repeated {run_count}x] {last.result}"}
                        )
                prev_key = key
                run_count = 1
                deduped.append(event)
            else:
                if run_count > 1 and prev_key is not None:
                    last = deduped[-1]
                    if isinstance(last, ToolEvent):
                        deduped[-1] = last.model_copy(
                            update={"result": f"[Repeated {run_count}x] {last.result}"}
                        )
                prev_key = None
                run_count = 0
                deduped.append(event)

        # Finalize trailing run
        if run_count > 1 and prev_key is not None:
            last = deduped[-1]
            if isinstance(last, ToolEvent):
                deduped[-1] = last.model_copy(
                    update={"result": f"[Repeated {run_count}x] {last.result}"}
                )

        return deduped

    def _compact_tool_event(self, event: ToolEvent) -> ToolEvent:
        if event.tool_name in ("browser_view", "browser_screenshot", "screen_capture"):
            result = event.result or ""
            if len(result) > self.max_screenshot_chars:
                return event.model_copy(
                    update={"result": f"[Screenshot compacted: {len(result)} chars]"}
                )

        if event.tool_name in SHELL_TOOLS:
            result = event.result or ""
            lines = result.splitlines()
            if len(lines) > self.max_shell_lines:
                tail = lines[-self.shell_tail_lines :]
                return event.model_copy(
                    update={
                        "result": f"[Output truncated from {len(lines)} lines]\n" + "\n".join(tail)
                    }
                )

        return event

    def _inject_constraints(self, session: Session, constraint_text: str) -> Session:
        """Inject constraints into the session.

        Looks for an existing system message to prepend to, or creates
        a new system message if none exists.

        Args:
            session: The compacted session.
            constraint_text: Formatted constraint text to inject.

        Returns:
            Session with constraints injected.
        """
        if not constraint_text:
            return session

        constraint_marker = self._CONSTRAINT_MARKER

        # Look for an existing injected constraint message
        for i, event in enumerate(session.events):
            if (
                isinstance(event, MessageEvent)
                and event.role == "assistant"
                and event.message.startswith(constraint_marker)
            ):
                # Refresh existing constraint message
                new_events = list(session.events)
                new_events[i] = event.model_copy(
                    update={"message": f"{constraint_marker}\n{constraint_text}"}
                )
                return session.replace_events(new_events)

        # Inject at the tail, not the head. Position matters: the paper's
        # K_ub condition (constraint immediately before the model's next
        # turn) gets >98% compliance vs top-of-context placement, which is
        # measured as the WORST position across every compactor tested.
        # See tasks/specs/side_constraint_integrity_plan.md Phase 4.3.
        new_events = list(session.events) + [
            MessageEvent(role="assistant", message=f"{constraint_marker}\n{constraint_text}")
        ]
        return session.replace_events(new_events)
