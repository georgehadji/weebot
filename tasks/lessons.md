---
status: reference
date: 2027-01-01
---

# Lessons

One entry per lesson: what went wrong, and the rule that prevents it.

- **Search `weebot/core` before writing a helper.** Several fixes of the defect hunt of 2026-12-31 first wrote a second copy of a rule that `weebot/core` already had, such as the atomic write in `durable_state.py` and the shell splitter in `shell_segments.py`. Two copies drift apart. Use the existing one, extend it, or say in a comment why it does not fit.
