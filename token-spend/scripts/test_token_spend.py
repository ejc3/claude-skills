"""python3 -m unittest discover -s token-spend/scripts"""
import json, os, subprocess, sys, tempfile, unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import token_spend as t

SCRIPT = os.path.join(HERE, "token_spend.py")


def line(at, id, model="claude-opus-5-6", new=0, five=0, hour=0, read=0, out=0):
    use = {"input_tokens": new, "cache_read_input_tokens": read, "output_tokens": out,
           "cache_creation": {"ephemeral_5m_input_tokens": five, "ephemeral_1h_input_tokens": hour}}
    return json.dumps({"type": "assistant", "timestamp": at, "message": {"id": id, "model": model, "usage": use}})


class Spend(unittest.TestCase):
    def run_on(self, main, helper, *more, more_files={}):
        with tempfile.TemporaryDirectory() as home:
            folder = os.path.join(home, "session")
            os.makedirs(os.path.join(folder, "subagents"))
            helpers = {"agent-a1": helper, **more_files}
            for name, lines in [(folder + ".jsonl", main)] + [(os.path.join(folder, "subagents", k + ".jsonl"), v) for k, v in helpers.items()]:
                with open(name, "w") as file:
                    file.write("\n".join(lines) + "\n")
            out = os.path.join(home, "out")
            ran = subprocess.run([sys.executable, SCRIPT, "--session", folder, "--since", "2026-01-02",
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
        self.assertEqual((day["usd"], day["helpers"], day["calls"]), (3.16, 1, 4))

    def test_a_helper_at_work_before_the_window_is_not_new_in_it(self):
        _, days = self.run_on([line("2026-01-02T10:00:00Z", "m1", new=1000)],
                              [line("2026-01-01T23:00:00Z", "h0", five=200_000), line("2026-01-02T09:00:00Z", "h1", five=200_000)])
        self.assertEqual([(d["day"], d["reloads"]) for d in days], [("2026-01-02", 1)])

    def test_a_model_without_a_price_is_said_and_not_counted_as_free(self):
        ran, _ = self.run_on([line("2026-01-02T10:00:00Z", "m1", new=1000), line("2026-01-02T10:01:00Z", "m2", model="claude-new-9", new=5)], [])
        self.assertEqual(ran.returncode, 1)
        self.assertIn("NOT COUNTED, no price here: claude-new-9 (1 lines)", ran.stdout)

    def test_a_model_without_a_price_is_named_when_it_is_all_there_is(self):
        ran, _ = self.run_on([line("2026-01-02T10:00:00Z", "m1", model="claude-new-9", new=5)], [])
        self.assertEqual(ran.returncode, 1)
        self.assertIn("claude-new-9", ran.stderr)

    def test_nothing_after_the_end_is_reported(self):
        ran, _ = self.run_on([line("2026-01-02T10:00:00Z", "m1", new=1000), line("2026-01-05T10:00:00Z", "m2", model="claude-new-9", new=5)],
                             [], "--until", "2026-01-03")
        self.assertEqual(ran.returncode, 0, ran.stdout)

    def test_hours_count_back_from_the_end_given(self):
        ran, _ = self.run_on([line("2026-01-02T10:30:00Z", "m1", new=1000)], [], "--since", "", "--until", "2026-01-02T11:00", "--hours", "1")
        self.assertIn("1 calls", ran.stdout, ran.stderr)

    def test_calls_that_cost_nothing_do_not_break_the_report(self):
        ran, _ = self.run_on([line("2026-01-02T10:00:00Z", "m1")], [])
        self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_every_large_memory_is_named_however_little_it_cost(self):
        main = [line("2026-01-02T10:00:00Z", "m1", new=1000)]
        others = {f"agent-b{n}": [line("2026-01-02T10:00:00Z", f"b{n}", out=100_000)] for n in range(12)}
        ran, _ = self.run_on(main, [line("2026-01-02T10:00:00Z", "h1", read=600_000)], more_files=others)
        self.assertIn("agent-a1", ran.stdout)
        self.assertIn("1 of 13", ran.stdout)

    def test_a_call_a_helper_repeats_is_the_main_chats(self):
        same = line("2026-01-02T10:00:00Z", "m1", new=1000)
        # The chat's file takes longer to read than the helper's, which must not decide whose call it was.
        ran, _ = self.run_on(["{}"] * 2_000_000 + [same], [same])
        self.assertIn("the main chat", ran.stdout)
        self.assertNotIn("agent-a1", ran.stdout)

    def test_us_only_inference_costs_a_tenth_more(self):
        self.assertAlmostEqual(sum(t.cost("claude-opus-5-6", {"input_tokens": 1_000_000, "inference_geo": "us"})[1]), 4.4)

    def test_a_session_by_id_is_found_where_claude_code_keeps_its_records(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, "projects", "p"))
            with open(os.path.join(home, "projects", "p", "example-session.jsonl"), "w") as file:
                file.write(line("2026-01-02T10:00:00Z", "m1", new=1000) + "\n")
            env = {**os.environ, "CLAUDE_CONFIG_DIR": home, "CLAUDE_CODE_SESSION_ID": "example-session"}
            run = lambda *more: subprocess.run([sys.executable, SCRIPT, "--since", "2026-01-02", *more], capture_output=True, text=True, env=env)
            self.assertIn("1 calls", run().stdout)
            self.assertIn("no records of session", run("--session", os.path.join(home, "projects", "typo")).stderr)

    def test_the_dearest_hour_crosses_the_clock_hour(self):
        calls = [(at, "a", "claude-opus-5-6", (0, 0, 0, 0, 0), (0, 0, 0, 0, usd)) for at, usd in
                 (("2026-01-02T10:30:00", 5), ("2026-01-02T11:20:00", 7), ("2026-01-02T12:00:00", 1))]
        self.assertEqual(t.analyse(calls, timezone.utc)["peak"], (12.0, datetime(2026, 1, 2, 11, 20, tzinfo=timezone.utc)))

    def test_the_hour_that_comes_twice_in_autumn_is_two_hours(self):
        calls = [(at, "a", "claude-opus-5-6", (0, 0, 0, 0, 0), (0, 0, 0, 0, 1)) for at in ("2026-11-01T05:30:00", "2026-11-01T06:30:00")]
        hours = [row["hour"] for row in t.analyse(calls, ZoneInfo("America/New_York"))["hours"]]
        self.assertEqual(hours, ["2026-11-01T01-0400", "2026-11-01T01-0500"])

    def test_a_time_with_its_own_offset_keeps_it(self):
        _, days = self.run_on([line("2026-01-02T10:00:00Z", "m1", new=1_000_000), line("2026-01-02T12:00:00Z", "m2", new=1_000_000)], [],
                              "--since", "2026-01-02T11:00:00Z", "--zone", "America/New_York")
        self.assertEqual(days[0]["calls"], 1)

    def test_calls_an_hour_apart_are_not_in_one_hour(self):
        calls = [(at, "a", "claude-opus-5-6", (0, 0, 0, 0, 0), (0, 0, 0, 0, 5)) for at in ("2026-01-02T10:00:00", "2026-01-02T11:00:00")]
        self.assertEqual(t.analyse(calls, timezone.utc)["peak"][0], 5)

    def test_the_tables_say_which_models_are_missing_from_them(self):
        with tempfile.TemporaryDirectory() as home:
            session = os.path.join(home, "s")
            with open(session + ".jsonl", "w") as file:
                file.write(line("2026-01-02T10:00:00Z", "m1", new=1000) + "\n" + line("2026-01-02T10:01:00Z", "m2", model="claude-new-9", new=5) + "\n")
            subprocess.run([sys.executable, os.path.join(HERE, "token_spend.py"), "--session", session, "--since", "2026-01-02", "--out", home], capture_output=True)
            with open(os.path.join(home, "summary.json")) as file:
                self.assertEqual(json.load(file)[0]["models_without_a_price"], ["claude-new-9"])


if __name__ == "__main__":
    unittest.main()
