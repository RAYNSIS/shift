import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deadline_gate import gate  # noqa: E402

NOON = time.mktime((2026, 12, 3, 12, 0, 0, 0, 0, -1))


class Parse(unittest.TestCase):
    def test_durations_and_clock_times(self):
        self.assertEqual(gate.parse("keep working for 3 hours", NOON), NOON + 3 * 3600)
        self.assertEqual(gate.parse("Don't stop for another 45 minutes please", NOON), NOON + 45 * 60)
        self.assertEqual(gate.parse("work until 17:30 on the backlog", NOON), NOON + 5.5 * 3600)
        self.assertEqual(gate.parse("keep going until 5pm", NOON), NOON + 5 * 3600)
        self.assertEqual(gate.parse("continue till 11:00", NOON), NOON + gate.MAX_HOURS * 3600)   # tomorrow, capped

    def test_needs_a_work_verb_and_caps_the_length(self):
        self.assertIsNone(gate.parse("the meeting is until 5pm", NOON))
        self.assertIsNone(gate.parse("fix the login bug", NOON))
        self.assertIsNone(gate.parse("keep working until 25:99", NOON))
        self.assertEqual(gate.parse("keep working for 40 hours", NOON), NOON + gate.MAX_HOURS * 3600)
        self.assertIsNone(gate.parse("work for 2 hours " + "x" * 2000, NOON))


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.dict(os.environ, {"DEADLINE_GATE_HOME": self.tmp.name})
        self.patch.start()
        self.transcript = Path(self.tmp.name) / "t.jsonl"
        self.transcript.write_text("")
        self.event = {"session_id": "s1", "transcript_path": str(self.transcript)}

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def work(self):
        with open(self.transcript, "a") as f:
            f.write('{"type":"tool_use"}\n')

    def test_blocks_until_deadline_then_releases(self):
        self.assertIn("13:00", gate.on_prompt({**self.event, "prompt": "keep working for 1 hour"}, NOON))
        self.work()
        self.assertIn("Do not end the turn", gate.on_stop(self.event, NOON + 60))
        self.work()
        self.assertIn("block 2", gate.on_stop(self.event, NOON + 600))
        self.assertEqual(gate.on_stop(self.event, NOON + 3600 - 60), "")      # under two minutes left
        self.assertIsNone(gate._read("s1"))

    def test_release_phrase_idle_and_other_sessions(self):
        gate.on_prompt({**self.event, "prompt": "don't stop for 2 hours"}, NOON)
        self.assertEqual(gate.on_stop({"session_id": "other", "transcript_path": str(self.transcript)}, NOON + 60), "")
        self.assertNotEqual(gate.on_stop(self.event, NOON + 60), "")          # first block, no tool call yet: idle 1
        self.assertEqual(gate.on_stop(self.event, NOON + 120), "")            # second in a row with no work: let go
        self.work()
        self.assertNotEqual(gate.on_stop(self.event, NOON + 180), "")         # work happened: blocks again
        self.assertEqual(gate.on_stop({**self.event, "last_assistant_message": "order-complete: 5 of 5 items verified"}, NOON + 240), "")
        self.assertIsNone(gate._read("s1"))

    def test_cancel_cap_and_unreadable_transcript(self):
        gate.on_prompt({**self.event, "prompt": "work for 3 hours"}, NOON)
        self.assertEqual(gate.on_stop({"session_id": "s1", "transcript_path": "/nonexistent"}, NOON + 60), "")
        self.assertIn("cancelled", gate.on_prompt({**self.event, "prompt": "stop"}, NOON + 90))
        self.assertEqual(gate.on_stop(self.event, NOON + 120), "")
        gate.on_prompt({**self.event, "prompt": "work for 3 hours"}, NOON)
        order = gate._read("s1"); order["blocks"] = gate.MAX_BLOCKS; gate._write("s1", order)
        self.assertEqual(gate.on_stop(self.event, NOON + 60), "")
        events = [json.loads(l)["event"] for l in (Path(self.tmp.name) / "log.jsonl").read_text().splitlines()]
        self.assertEqual(events, ["order", "cancelled", "order", "max_blocks"])

    def test_install_and_undo_leave_other_hooks_alone(self):
        cfg = Path(self.tmp.name) / "claude"
        cfg.mkdir()
        mine = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}
        (cfg / "settings.json").write_text(json.dumps(mine))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(cfg)}), mock.patch("builtins.print"):
            gate.main(["install"]); gate.main(["install"])
            now = json.loads((cfg / "settings.json").read_text())
            self.assertEqual(len(now["hooks"]["Stop"]), 2)
            self.assertEqual(len(now["hooks"]["UserPromptSubmit"]), 1)
            gate.main(["undo"])
        self.assertEqual(json.loads((cfg / "settings.json").read_text()), mine)


if __name__ == "__main__":
    unittest.main()
