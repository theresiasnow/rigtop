# rigtop — invariant dispositions

**Invariant class: transmit safety and rig-protocol framing.** A finding is in this class when
it concerns any of:

- PTT release or the TX watchdog being reported as done without a read-back confirming RX,
  or UNKNOWN being reported as RX;
- an automatic or implicit transmission (beacon, PTT) that is not behind an explicit opt-in;
- more than one command in flight on the `RigctldSource` socket, or a reply that can be
  attributed to the wrong request (framing, timeout, desync);
- blocking rig I/O on the Textual UI thread without a bound.

`fixed` on the fix agent's word alone is not enough for these. Close each with one of:

1. **mechanized** — a test that fails when the invariant is broken (for example against the
   fake rigctld server in `tests/test_rigctld.py` or the `TxWatchdog` simulator in
   `tests/test_app.py`), shown failing without the fix and passing with it;
2. **independently verified** — a second reader, not the fix agent, re-checked the changed code
   against the invariant and says so with file and line;
3. **`deferred: <issue or reason>`** — an explicit issue number or reason.

Never drop one silently, and never mark one `fixed` without one of the three.
