"""python3 -m unittest discover -s token-spend/scripts"""
import json, os, subprocess, sys, tempfile, unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import token_spend as t


def line(at, id, model="claude-opus-5-6", new=0, five=0, hour=0, read=0, out=0):
    use = {"input_tokens": new, "cache_read_input_tokens": read, "output_tokens": out,
           "cache_creation": {"ephemeral_5m_input_tokens": five, "ephemeral_1h_input_tokens": hour}}
    return json.dumps({"type": "assistant", "timestamp": at, "message": {"id": id, "model": model, "usage": use}})


class Spend(unittest.TestCase):
    def run_on(self, main, helper, *more):
        with tempfile.TemporaryDirectory() as home:
            folder = os.path.join(home, "session")
            os.makedirs(os.path.join(folder, "subagents"))
            for name, lines in ((folder + ".jsonl", main), (os.path.join(folder, "subagents", "agent-a1.jsonl"), helper)):
                with open(name, "w") as file:
                    file.write("\n".join(lines) + "\n")
            out = os.path.join(home, "out")
            ran = subprocess.run([sys.executable, os.path.join(HERE, "token_spend.py"), "--session", folder, "--since", "2026-01-02",
                                  "--out", out, *more], capture_output=True, text=True)
            days = json.load(open(os.path.join(out, "days.json"))) if os.path.exists(out) else None
            return ran, days

    def test_an_expired_memory_is_told_from_new_reading(self):
        ran, days = self.run_on([line("2026-01-02T10:00:00Z", "m1", five=200_000)], [
            line("2026-01-02T10:00:00Z", "h1", five=200_000, out=1000),   # its first call: new reading
            line("2026-01-02T10:00:00Z", "h1", five=200_000, out=1000),   # the same call, written twice
            line("2026-01-02T10:01:00Z", "h2", five=10_000, read=200_000),
            line("2026-01-02T10:20:00Z", "h3", five=210_000),             # the memory had run out
        ])
        self.assertEqual(ran.returncode, 0, ran.stderr)
        [day] = days
        self.assertEqual((day["reload"], day["reloads"]), (1.05, 1))
        self.assertEqual((day["fresh"], day["reread"], day["answers"]), (2.05, 0.04, 0.02))
        self.assertEqual((day["usd"], day["helpers"], day["calls"]), (3.16, 2, 4))

    def test_a_helper_at_work_before_the_window_is_not_new_in_it(self):
        _, days = self.run_on([line("2026-01-02T10:00:00Z", "m1", new=1000)],
                              [line("2026-01-01T23:00:00Z", "h0", five=200_000), line("2026-01-02T09:00:00Z", "h1", five=200_000)])
        self.assertEqual([(d["day"], d["reloads"]) for d in days], [("2026-01-02", 1)])

    def test_a_model_without_a_price_is_said_and_not_counted_as_free(self):
        ran, _ = self.run_on([line("2026-01-02T10:00:00Z", "m1", new=1000), line("2026-01-02T10:01:00Z", "m2", model="claude-new-9", new=5)], [])
        self.assertEqual(ran.returncode, 1)
        self.assertIn("NOT COUNTED, no price here: claude-new-9 (1 lines)", ran.stdout)

    def test_the_dearest_hour_crosses_the_clock_hour(self):
        calls = [(at, "a", "claude-opus-5-6", (0, 0, 0, 0, 0), (0, 0, 0, 0, usd)) for at, usd in
                 (("2026-01-02T10:30:00", 5), ("2026-01-02T11:20:00", 7), ("2026-01-02T12:00:00", 1))]
        self.assertEqual(t.analyse(calls, timezone.utc)["peak"], (12.0, datetime(2026, 1, 2, 11, 20, tzinfo=timezone.utc)))


if __name__ == "__main__":
    unittest.main()
