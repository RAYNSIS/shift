# deadline-gate (working name)

**"Keep working until 17:30" should still be true at 16:00.**

You give Claude Code a timed order. It finishes one item, writes a tidy summary and stops. You type "continue".
Again. And again. In the setup this was extracted from, the owner gave 14 timed orders in 30 days and had to
re-issue every one of them by hand.

deadline-gate keeps the order per session and turns back every attempt to end the turn until the deadline.

```
pip install deadline-gate
deadline-gate install
```

Then just say it:

- `keep working until 17:30`
- `don't stop for 3 hours`
- `carry on for another 45 minutes`

`deadline-gate status` shows active orders. `deadline-gate undo` removes the two hooks.

## It cannot loop forever

The order is released when any of these is true:

| Condition | Why |
|---|---|
| The deadline passed | The order is over. |
| The answer contains `order-complete: <what was measured>` | Nothing in scope is left; the reason is logged. |
| Two blocks in a row with no tool call | The agent has nothing to do or is stuck; forcing it only burns tokens. |
| 40 blocks issued | Hard ceiling. |
| You type `stop`, `that's enough` or `cancel the order` | You are in charge. |
| `DEADLINE_GATE=off` is set | Kill switch. |

Orders are capped at 9 hours. A prompt needs both a time and a work verb, so "the meeting runs until 5pm"
is not an order. If the transcript cannot be read, the gate does not block.

## How it works

Two hooks, one file, standard library only.

- `UserPromptSubmit`: parses the order, stores the deadline in `~/.deadline-gate/orders/<session>.json`,
  and reminds the model of the time left on every prompt.
- `Stop`: while an order is active, returns `{"decision": "block", "reason": ...}` naming the deadline and
  asking for the next item in scope.

Every decision is one line in `~/.deadline-gate/log.jsonl`.

## Limits

- English order phrases only in 0.1.
- Tested on macOS with Python 3.9.
- An order belongs to one session. Other sessions are not affected.

## Tests

```
python -m unittest discover tests
```
