"""python3 -m unittest discover -s token-spend/scripts"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest import mock
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import token_spend as t

SCRIPT = os.path.join(HERE, "token_spend.py")
# The tests price only what the script knows, whatever price file the machine running them has.
NO_PRICES = os.path.join(tempfile.mkdtemp(), "prices.json")
with open(NO_PRICES, "w") as file:
    file.write("{}")
os.environ["TOKEN_SPEND_PRICES"] = NO_PRICES


def line(at, id, model="claude-opus-5-6", new=0, five=0, hour=0, read=0, out=0):
    use = {
        "input_tokens": new,
        "cache_read_input_tokens": read,
        "output_tokens": out,
        "cache_creation": {
            "ephemeral_5m_input_tokens": five,
            "ephemeral_1h_input_tokens": hour,
        },
    }
    return json.dumps(
        {
            "type": "assistant",
            "timestamp": at,
            "message": {"id": id, "model": model, "usage": use},
        }
    )


def prompt(at, text, origin="human", entrypoint="cli"):
    return json.dumps(
        {
            "type": "user",
            "timestamp": at,
            "turnOrigin": origin,
            "entrypoint": entrypoint,
            "message": {"role": "user", "content": text},
        }
    )


class Spend(unittest.TestCase):
    def run_on(self, main, helper, *more, more_files=None):
        with tempfile.TemporaryDirectory() as home:
            folder = os.path.join(home, "session")
            os.makedirs(os.path.join(folder, "subagents"))
            helpers = {"agent-a1": helper, **(more_files or {})}
            for name, lines in [(folder + ".jsonl", main)] + [
                (os.path.join(folder, "subagents", k + ".jsonl"), v)
                for k, v in helpers.items()
            ]:
                with open(name, "w") as file:
                    file.write("\n".join(lines) + "\n")
            out = os.path.join(home, "out")
            ran = subprocess.run(
                [
                    sys.executable,
                    SCRIPT,
                    "--session",
                    folder,
                    "--since",
                    "2026-01-02",
                    "--out",
                    out,
                    *more,
                ],
                capture_output=True,
                text=True,
            )
            days = (
                json.load(open(os.path.join(out, "days.json")))
                if os.path.exists(out)
                else None
            )
            return ran, days

    def test_an_expired_memory_is_told_from_new_reading(self):
        ran, days = self.run_on(
            [line("2026-01-02T10:00:00Z", "m1", five=200_000)],
            [
                line(
                    "2026-01-02T10:00:00Z", "h1", five=200_000, out=1000
                ),  # its first call: new reading
                line(
                    "2026-01-02T10:00:00Z", "h1", five=200_000, out=1000
                ),  # the same call, written twice
                line("2026-01-02T10:01:00Z", "h2", five=10_000, read=200_000),
                line(
                    "2026-01-02T10:20:00Z", "h3", five=210_000
                ),  # the memory had run out
            ],
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        [day] = days
        self.assertEqual((day["reload"], day["reloads"]), (1.05, 1))
        self.assertEqual(
            (day["fresh"], day["reread"], day["answers"]), (2.05, 0.04, 0.02)
        )
        self.assertEqual((day["usd"], day["helpers"], day["calls"]), (3.16, 1, 4))

    def test_a_large_write_onto_a_warm_cache_is_not_a_reload(self):
        calls = [
            (
                "2026-01-02T10:00:00",
                "h",
                "claude-opus-5-6",
                (0, 50_000, 0, 0, 0),
                t.cost("claude-opus-5-6", {"cache_creation_input_tokens": 50_000})[1],
            ),
            (
                "2026-01-02T10:00:30",
                "h",
                "claude-opus-5-6",
                (0, 60_000, 0, 50_000, 0),
                t.cost(
                    "claude-opus-5-6",
                    {
                        "cache_creation_input_tokens": 60_000,
                        "cache_read_input_tokens": 50_000,
                    },
                )[1],
            ),
        ]
        self.assertEqual(t.analyse(calls, timezone.utc)["days"][0]["reloads"], 0)

    def test_a_one_hour_cache_has_not_expired_after_ten_minutes(self):
        calls = [
            (
                "2026-01-02T10:00:00",
                "h",
                "claude-opus-5-6",
                (0, 0, 200_000, 0, 0),
                (0, 0, 1.6, 0, 0),
            ),
            (
                "2026-01-02T10:10:00",
                "h",
                "claude-opus-5-6",
                (0, 0, 210_000, 0, 0),
                (0, 0, 1.68, 0, 0),
            ),
            (
                "2026-01-02T11:20:00",
                "h",
                "claude-opus-5-6",
                (0, 0, 220_000, 0, 0),
                (0, 0, 1.76, 0, 0),
            ),
        ]
        self.assertEqual(t.analyse(calls, timezone.utc)["days"][0]["reloads"], 1)

    def test_a_helper_at_work_before_the_window_is_not_new_in_it(self):
        _, days = self.run_on(
            [line("2026-01-02T10:00:00Z", "m1", new=1000)],
            [
                line("2026-01-01T23:00:00Z", "h0", five=200_000),
                line("2026-01-02T09:00:00Z", "h1", five=200_000),
            ],
        )
        self.assertEqual([(d["day"], d["reloads"]) for d in days], [("2026-01-02", 1)])

    def test_a_model_without_a_price_is_said_and_not_counted_as_free(self):
        ran, _ = self.run_on(
            [
                line("2026-01-02T10:00:00Z", "m1", new=1000),
                line("2026-01-02T10:01:00Z", "m2", model="claude-new-9", new=5),
            ],
            [],
        )
        self.assertEqual(ran.returncode, 1)
        self.assertIn("NOT COUNTED, no price here: claude-new-9 (1 lines)", ran.stdout)

    def test_a_model_without_a_price_is_named_when_it_is_all_there_is(self):
        ran, _ = self.run_on(
            [line("2026-01-02T10:00:00Z", "m1", model="claude-new-9", new=5)], []
        )
        self.assertEqual(ran.returncode, 1)
        self.assertIn("claude-new-9", ran.stderr)

    def test_nothing_after_the_end_is_reported(self):
        ran, _ = self.run_on(
            [
                line("2026-01-02T10:00:00Z", "m1", new=1000),
                line("2026-01-05T10:00:00Z", "m2", model="claude-new-9", new=5),
            ],
            [],
            "--until",
            "2026-01-03",
        )
        self.assertEqual(ran.returncode, 0, ran.stdout)

    def test_hours_count_back_from_the_end_given(self):
        ran, _ = self.run_on(
            [line("2026-01-02T10:30:00Z", "m1", new=1000)],
            [],
            "--since",
            "",
            "--until",
            "2026-01-02T11:00",
            "--hours",
            "1",
        )
        self.assertIn("1 calls", ran.stdout, ran.stderr)

    def test_calls_that_cost_nothing_do_not_break_the_report(self):
        ran, _ = self.run_on([line("2026-01-02T10:00:00Z", "m1")], [])
        self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_every_large_memory_is_named_however_little_it_cost(self):
        main = [line("2026-01-02T10:00:00Z", "m1", new=1000)]
        others = {
            f"agent-b{n}": [line("2026-01-02T10:00:00Z", f"b{n}", out=100_000)]
            for n in range(12)
        }
        ran, _ = self.run_on(
            main, [line("2026-01-02T10:00:00Z", "h1", read=600_000)], more_files=others
        )
        self.assertIn("agent-a1", ran.stdout)
        self.assertIn("1 of 13", ran.stdout)

    def test_each_conversation_says_the_model_most_of_its_cost_ran_on(self):
        ran, _ = self.run_on(
            [line("2026-01-02T10:00:00Z", "m1", new=1000)],
            [
                line("2026-01-02T10:01:00Z", "h1", new=1000),
                line("2026-01-02T10:02:00Z", "h2", "claude-sonnet-5-6", new=90_000),
            ],
        )
        [helper] = [text for text in ran.stdout.splitlines() if "agent-a1" in text]
        self.assertIn("  sonnet-5-6  ", helper)

    def test_a_call_a_helper_repeats_is_the_main_chats(self):
        same = line("2026-01-02T10:00:00Z", "m1", new=1000)
        # The chat's file takes longer to read than the helper's, which must not decide whose call it was.
        ran, _ = self.run_on(["{}"] * 2_000_000 + [same], [same])
        self.assertIn("the main chat", ran.stdout)
        self.assertNotIn("agent-a1", ran.stdout)

    def test_us_only_inference_costs_a_tenth_more(self):
        self.assertAlmostEqual(
            sum(
                t.cost(
                    "claude-opus-5-6",
                    {"input_tokens": 1_000_000, "inference_geo": "us"},
                )[1]
            ),
            4.4,
        )

    def test_a_session_by_id_is_found_where_claude_code_keeps_its_records(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, "projects", "p"))
            with open(
                os.path.join(home, "projects", "p", "example-session.jsonl"), "w"
            ) as file:
                file.write(line("2026-01-02T10:00:00Z", "m1", new=1000) + "\n")
            env = {
                **os.environ,
                "CLAUDE_CONFIG_DIR": home,
                "CLAUDE_CODE_SESSION_ID": "example-session",
            }

            def run(*more):
                return subprocess.run(
                    [sys.executable, SCRIPT, "--since", "2026-01-02", *more],
                    capture_output=True,
                    text=True,
                    env=env,
                )

            self.assertIn("1 calls", run().stdout)
            self.assertIn(
                "no records of session",
                run("--session", os.path.join(home, "projects", "typo")).stderr,
            )

    def test_the_dearest_hour_crosses_the_clock_hour(self):
        calls = [
            (at, "a", "claude-opus-5-6", (0, 0, 0, 0, 0), (0, 0, 0, 0, usd))
            for at, usd in (
                ("2026-01-02T10:30:00", 5),
                ("2026-01-02T11:20:00", 7),
                ("2026-01-02T12:00:00", 1),
            )
        ]
        self.assertEqual(
            t.analyse(calls, timezone.utc)["peak"],
            (12.0, datetime(2026, 1, 2, 11, 20, tzinfo=timezone.utc)),
        )

    def test_the_hour_that_comes_twice_in_autumn_is_two_hours(self):
        calls = [
            (at, "a", "claude-opus-5-6", (0, 0, 0, 0, 0), (0, 0, 0, 0, 1))
            for at in ("2026-11-01T05:30:00", "2026-11-01T06:30:00")
        ]
        hours = [
            row["hour"]
            for row in t.analyse(calls, ZoneInfo("America/New_York"))["hours"]
        ]
        self.assertEqual(hours, ["2026-11-01T01-0400", "2026-11-01T01-0500"])

    def test_a_time_with_its_own_offset_keeps_it(self):
        _, days = self.run_on(
            [
                line("2026-01-02T10:00:00Z", "m1", new=1_000_000),
                line("2026-01-02T12:00:00Z", "m2", new=1_000_000),
            ],
            [],
            "--since",
            "2026-01-02T11:00:00Z",
            "--zone",
            "America/New_York",
        )
        self.assertEqual(days[0]["calls"], 1)

    def test_calls_an_hour_apart_are_not_in_one_hour(self):
        calls = [
            (at, "a", "claude-opus-5-6", (0, 0, 0, 0, 0), (0, 0, 0, 0, 5))
            for at in ("2026-01-02T10:00:00", "2026-01-02T11:00:00")
        ]
        self.assertEqual(t.analyse(calls, timezone.utc)["peak"][0], 5)

    def test_the_tables_say_which_models_are_missing_from_them(self):
        with tempfile.TemporaryDirectory() as home:
            session = os.path.join(home, "s")
            with open(session + ".jsonl", "w") as file:
                file.write(
                    line("2026-01-02T10:00:00Z", "m1", new=1000)
                    + "\n"
                    + line("2026-01-02T10:01:00Z", "m2", model="claude-new-9", new=5)
                    + "\n"
                )
            subprocess.run(
                [
                    sys.executable,
                    os.path.join(HERE, "token_spend.py"),
                    "--session",
                    session,
                    "--since",
                    "2026-01-02",
                    "--out",
                    home,
                ],
                capture_output=True,
            )
            with open(os.path.join(home, "summary.json")) as file:
                self.assertEqual(
                    json.load(file)[0]["models_without_a_price"], ["claude-new-9"]
                )

    def test_an_earlier_model_has_its_own_price(self):
        def million(kind):
            return {kind: 1_000_000}

        self.assertAlmostEqual(
            sum(t.cost("claude-opus-5", million("input_tokens"))[1]), 5
        )
        self.assertAlmostEqual(
            sum(t.cost("claude-fable-5-1", million("cache_read_input_tokens"))[1]), 0.25
        )
        self.assertAlmostEqual(
            sum(t.cost("claude-fable-5", million("cache_read_input_tokens"))[1]), 1
        )
        self.assertAlmostEqual(
            sum(t.cost("claude-sonnet-5", million("cache_read_input_tokens"))[1]), 0.2
        )

    def test_a_later_version_is_not_priced_as_an_earlier_one(self):
        self.assertIsNone(t.cost("claude-opus-5-7", {"input_tokens": 1}))
        self.assertIsNotNone(t.cost("claude-haiku-4-5-20251001", {"input_tokens": 1}))

    def test_a_price_file_prices_a_model_the_script_does_not_know(self):
        with tempfile.TemporaryDirectory() as home:
            prices = os.path.join(home, "prices.json")
            with open(prices, "w") as file:
                json.dump(
                    {"house-model": "opus-5-5", "other-model": [1, 1, 1, 1, 1]}, file
                )
            session = os.path.join(home, "s")
            with open(session + ".jsonl", "w") as file:
                file.write(
                    line(
                        "2026-01-02T10:00:00Z", "m1", model="house-model", new=1_000_000
                    )
                    + "\n"
                    + line(
                        "2026-01-02T10:01:00Z", "m2", model="other-model", out=1_000_000
                    )
                    + "\n"
                )
            ran = subprocess.run(
                [sys.executable, SCRIPT, "--session", session, "--since", "2026-01-02"],
                capture_output=True,
                text=True,
                env={**os.environ, "TOKEN_SPEND_PRICES": prices},
            )
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            self.assertIn("$5.00 at list price", ran.stdout)
            self.assertIn(
                f"priced by {prices}: house-model (as opus-5-5), other-model",
                ran.stdout,
            )

    def test_a_price_file_naming_an_unknown_model_is_refused(self):
        with tempfile.TemporaryDirectory() as home:
            prices = os.path.join(home, "prices.json")
            with open(prices, "w") as file:
                json.dump({"house-model": "opus-9"}, file)
            with open(os.path.join(home, "s.jsonl"), "w") as file:
                file.write(line("2026-01-02T10:00:00Z", "m1", new=1000) + "\n")
            ran = subprocess.run(
                [
                    sys.executable,
                    SCRIPT,
                    "--session",
                    os.path.join(home, "s"),
                    "--since",
                    "2026-01-02",
                ],
                capture_output=True,
                text=True,
                env={**os.environ, "TOKEN_SPEND_PRICES": prices},
            )
            self.assertNotEqual(ran.returncode, 0)
            self.assertIn("opus-9", ran.stderr)

    def test_a_price_file_it_cannot_use_is_refused_by_name(self):
        for given in (
            [["house-model", "opus-5-5"]],
            {"house-model": [True, 1, 1, 1, 1]},
            {"house-model": [-1, 1, 1, 1, 1]},
        ):
            with self.subTest(given=given), tempfile.TemporaryDirectory() as home:
                prices = os.path.join(home, "prices.json")
                with open(prices, "w") as file:
                    json.dump(given, file)
                with open(os.path.join(home, "s.jsonl"), "w") as file:
                    file.write(line("2026-01-02T10:00:00Z", "m1", new=1000) + "\n")
                ran = subprocess.run(
                    [
                        sys.executable,
                        SCRIPT,
                        "--session",
                        os.path.join(home, "s"),
                        "--since",
                        "2026-01-02",
                    ],
                    capture_output=True,
                    text=True,
                    env={**os.environ, "TOKEN_SPEND_PRICES": prices},
                )
                self.assertTrue(
                    ran.stderr.startswith(f"price file {prices}: "), ran.stderr
                )

    def test_a_session_is_found_by_the_start_of_its_id(self):
        with tempfile.TemporaryDirectory() as home:
            for name in ("abc123-one", "abd456-two"):
                os.makedirs(os.path.join(home, "projects", "p"), exist_ok=True)
                with open(
                    os.path.join(home, "projects", "p", name + ".jsonl"), "w"
                ) as file:
                    file.write(line("2026-01-02T10:00:00Z", name, new=1000) + "\n")

            def run(id):
                return subprocess.run(
                    [sys.executable, SCRIPT, "--session", id, "--since", "2026-01-02"],
                    capture_output=True,
                    text=True,
                    env={**os.environ, "CLAUDE_CONFIG_DIR": home},
                )

            self.assertIn("1 calls", run("abc").stdout)
            self.assertIn("2 sessions start with ab", run("ab").stderr)

    def test_every_session_is_one_line_dearest_first_with_its_folder_and_name(self):
        with tempfile.TemporaryDirectory() as home:
            project = os.path.join(home, "projects", "p")
            os.makedirs(os.path.join(project, "cheap", "subagents"))
            with open(os.path.join(project, "dear.jsonl"), "w") as file:
                entry = json.loads(line("2026-01-02T10:00:00Z", "d1", new=1_000_000))
                file.write(
                    json.dumps({**entry, "cwd": "/src/app"})
                    + "\n"
                    + json.dumps(
                        {"type": "custom-title", "customTitle": "fix the build"}
                    )
                    + "\n"
                )
            with open(os.path.join(project, "cheap.jsonl"), "w") as file:
                file.write(line("2026-01-02T10:00:00Z", "c1", new=1000) + "\n")
            with open(
                os.path.join(project, "cheap", "subagents", "agent-x.jsonl"), "w"
            ) as file:
                file.write(line("2026-01-02T10:05:00Z", "c2", new=1000) + "\n")
            with open(os.path.join(project, "stale.jsonl"), "w") as file:
                file.write(line("2025-12-01T10:00:00Z", "o1", new=1000) + "\n")
            ran = subprocess.run(
                [sys.executable, SCRIPT, "--all", "--since", "2026-01-02"],
                capture_output=True,
                text=True,
                env={**os.environ, "CLAUDE_CONFIG_DIR": home},
            )
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            rows = [
                text
                for text in ran.stdout.splitlines()
                if text.strip().startswith(("4.00", "0.01"))
            ]
            self.assertEqual(len(rows), 2, ran.stdout)
            self.assertIn("dear  /src/app  fix the build", rows[0])
            self.assertIn("cheap", rows[1])
            self.assertIn("1", rows[1].split()[3])  # its helper
            self.assertNotIn("stale", ran.stdout)

    def test_every_session_says_how_much_of_its_helpers_ran_on_opus_or_above(self):
        with tempfile.TemporaryDirectory() as home:
            project = os.path.join(home, "projects", "p")
            os.makedirs(os.path.join(project, "s", "subagents"))
            with open(os.path.join(project, "s.jsonl"), "w") as file:
                file.write(line("2026-01-02T10:00:00Z", "m1", new=1_000_000) + "\n")
            with open(
                os.path.join(project, "s", "subagents", "agent-a.jsonl"), "w"
            ) as file:
                file.write(
                    line(
                        "2026-01-02T10:01:00Z",
                        "a1",
                        model="claude-opus-5-6",
                        new=750_000,
                    )
                    + "\n"
                )
            with open(
                os.path.join(project, "s", "subagents", "agent-b.jsonl"), "w"
            ) as file:
                file.write(
                    line(
                        "2026-01-02T10:02:00Z",
                        "b1",
                        model="claude-sonnet-5-6",
                        new=500_000,
                    )
                    + "\n"
                )
            ran = subprocess.run(
                [sys.executable, SCRIPT, "--all", "--since", "2026-01-02"],
                capture_output=True,
                text=True,
                env={**os.environ, "CLAUDE_CONFIG_DIR": home},
            )
            [row] = [
                text
                for text in ran.stdout.splitlines()
                if text.strip().startswith("8.00")
            ]
            self.assertEqual(row.split()[4], "75%", ran.stdout)

    def test_a_price_file_replaces_a_published_price_and_says_so(self):
        with tempfile.TemporaryDirectory() as home:
            prices = os.path.join(home, "prices.json")
            with open(prices, "w") as file:
                json.dump(
                    {"opus-5-6": [1, 1, 1, 1, 1], "house-model": "opus-5-6"}, file
                )
            with open(os.path.join(home, "s.jsonl"), "w") as file:
                file.write(
                    line("2026-01-02T10:00:00Z", "m1", new=1_000_000)
                    + "\n"
                    + line(
                        "2026-01-02T10:01:00Z", "m2", model="house-model", new=1_000_000
                    )
                    + "\n"
                )
            ran = subprocess.run(
                [
                    sys.executable,
                    SCRIPT,
                    "--session",
                    os.path.join(home, "s"),
                    "--since",
                    "2026-01-02",
                ],
                capture_output=True,
                text=True,
                env={**os.environ, "TOKEN_SPEND_PRICES": prices},
            )
            self.assertIn("$2.00 at list price", ran.stdout, ran.stdout + ran.stderr)
            self.assertIn("replacing the published price of opus-5-6", ran.stdout)

    def test_a_price_file_adds_a_more_particular_name(self):
        with tempfile.TemporaryDirectory() as home:
            prices = os.path.join(home, "prices.json")
            with open(prices, "w") as file:
                json.dump({"opus-5-6-house": [1, 1, 1, 1, 1]}, file)
            with open(os.path.join(home, "s.jsonl"), "w") as file:
                file.write(
                    line("2026-01-02T10:00:00Z", "m1", new=1_000_000)
                    + "\n"
                    + line(
                        "2026-01-02T10:01:00Z",
                        "m2",
                        model="claude-opus-5-6-house",
                        new=1_000_000,
                    )
                    + "\n"
                )
            ran = subprocess.run(
                [
                    sys.executable,
                    SCRIPT,
                    "--session",
                    os.path.join(home, "s"),
                    "--since",
                    "2026-01-02",
                ],
                capture_output=True,
                text=True,
                env={**os.environ, "TOKEN_SPEND_PRICES": prices},
            )
            self.assertIn("$5.00 at list price", ran.stdout, ran.stdout + ran.stderr)
            self.assertNotIn("replacing", ran.stdout)

    def test_a_price_that_is_not_finite_is_refused(self):
        with tempfile.TemporaryDirectory() as home:
            prices = os.path.join(home, "prices.json")
            with open(prices, "w") as file:
                json.dump({"house-model": [float("inf"), 1, 1, 1, 1]}, file)
            with open(os.path.join(home, "s.jsonl"), "w") as file:
                file.write(line("2026-01-02T10:00:00Z", "m1", new=1000) + "\n")
            ran = subprocess.run(
                [
                    sys.executable,
                    SCRIPT,
                    "--session",
                    os.path.join(home, "s"),
                    "--since",
                    "2026-01-02",
                ],
                capture_output=True,
                text=True,
                env={**os.environ, "TOKEN_SPEND_PRICES": prices},
            )
            self.assertTrue(ran.stderr.startswith(f"price file {prices}: "), ran.stderr)

    def test_a_session_whose_chat_is_older_than_the_window_keeps_its_folder_and_name(
        self,
    ):
        with tempfile.TemporaryDirectory() as home:
            project = os.path.join(home, "projects", "p")
            os.makedirs(os.path.join(project, "s", "subagents"))
            main = os.path.join(project, "s.jsonl")
            with open(main, "w") as file:
                entry = json.loads(line("2025-12-01T10:00:00Z", "m1", new=1000))
                file.write(
                    json.dumps({**entry, "cwd": "/src/app"})
                    + "\n"
                    + json.dumps(
                        {"type": "custom-title", "customTitle": "fix the build"}
                    )
                    + "\n"
                )
            os.utime(main, (1764583200, 1764583200))  # 2025-12-01
            with open(
                os.path.join(project, "s", "subagents", "agent-a.jsonl"), "w"
            ) as file:
                file.write(line("2026-01-02T10:00:00Z", "a1", new=1000) + "\n")
            ran = subprocess.run(
                [sys.executable, SCRIPT, "--all", "--since", "2026-01-02"],
                capture_output=True,
                text=True,
                env={**os.environ, "CLAUDE_CONFIG_DIR": home},
            )
            self.assertIn(
                "s  /src/app  fix the build", ran.stdout, ran.stdout + ran.stderr
            )

    def test_every_session_says_which_prices_came_from_the_price_file(self):
        with tempfile.TemporaryDirectory() as home:
            prices = os.path.join(home, "prices.json")
            with open(prices, "w") as file:
                json.dump({"house-model": "opus-5-5"}, file)
            os.makedirs(os.path.join(home, "projects", "p"))
            with open(os.path.join(home, "projects", "p", "s.jsonl"), "w") as file:
                file.write(
                    line("2026-01-02T10:00:00Z", "m1", model="house-model", new=1000)
                    + "\n"
                )
            ran = subprocess.run(
                [sys.executable, SCRIPT, "--all", "--since", "2026-01-02"],
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "CLAUDE_CONFIG_DIR": home,
                    "TOKEN_SPEND_PRICES": prices,
                },
            )
            self.assertIn(
                f"priced by {prices}: house-model (as opus-5-5)",
                ran.stdout,
                ran.stdout + ran.stderr,
            )

    def check(self, home, *more, until="2026-01-02T10:21", chat=None):
        """Runs the check on one session with every finding but `large` and a main chat of a million tokens, and returns its line and the output."""
        project = os.path.join(home, "projects", "p")
        os.makedirs(os.path.join(project, "s", "subagents"), exist_ok=True)
        with open(os.path.join(project, "s.jsonl"), "w") as file:
            file.write(line("2026-01-02T10:00:00Z", "m1", new=1_000_000) + "\n")
            file.write((chat or line("2026-01-02T10:20:30Z", "m2", read=1000)) + "\n")
        with open(
            os.path.join(project, "s", "subagents", "agent-a.jsonl"), "w"
        ) as file:
            file.write(line("2026-01-02T10:01:00Z", "a1", five=200_000) + "\n")
            file.write(line("2026-01-02T10:20:00Z", "a2", five=210_000) + "\n")
        window = ["--since", "2026-01-02", "--until", until]
        ran = subprocess.run(
            [sys.executable, SCRIPT, "--all", *window, *more],
            capture_output=True,
            text=True,
            env={**os.environ, "CLAUDE_CONFIG_DIR": home},
        )
        [row] = [text for text in ran.stdout.splitlines() if " s  " in text] or [""]
        return row, ran.stdout + ran.stderr

    def test_a_finding_is_held_back_only_once_its_message_was_sent(self):
        with tempfile.TemporaryDirectory() as home:
            told = os.path.join(home, "told.json")
            for _ in range(2):  # looking is not telling
                row, out = self.check(home, "--told", told)
                self.assertIn("reload,opus", row, out)
            sent = subprocess.run(
                [sys.executable, SCRIPT, "--told", told, "--sent", "s:reload"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(sent.returncode, 0, sent.stderr)
            row, out = self.check(home, "--told", told)
            self.assertIn("  opus  ", row, out)
            self.assertNotIn("reload", row)
            self.assertIn("left out: s reload\n", out)

    def test_a_sent_finding_that_does_not_exist_is_refused(self):
        with tempfile.TemporaryDirectory() as home:
            told = os.path.join(home, "told.json")
            for sent in ("s", "s:", "s:reloads"):
                with self.subTest(sent=sent):
                    ran = subprocess.run(
                        [sys.executable, SCRIPT, "--told", told, "--sent", sent],
                        capture_output=True,
                        text=True,
                    )
                    self.assertIn("--sent needs", ran.stderr)
                    self.assertFalse(os.path.exists(told))

    def test_an_idle_session_whose_cache_expired_is_listed_and_not_to_be_messaged(self):
        with tempfile.TemporaryDirectory() as home:
            row, out = self.check(home, until="2026-01-02T10:40")
            self.assertIn("  -  ", row, out)
            self.assertIn("idle", out)
            self.assertIn("s reload,opus", out)

    def test_a_chat_on_the_one_hour_cache_is_not_idle_after_twenty_minutes(self):
        with tempfile.TemporaryDirectory() as home:
            chat = line("2026-01-02T10:20:30Z", "m2", hour=1000)
            row, out = self.check(home, until="2026-01-02T10:40", chat=chat)
            self.assertIn("reload,opus", row, out)

    def test_a_reload_says_whether_helpers_or_the_chat_paid_for_it(self):
        with tempfile.TemporaryDirectory() as home:
            row, out = self.check(home)  # its helper reloads
            self.assertEqual(row.split()[1:3], ["17%", "17%"], out)
        with tempfile.TemporaryDirectory() as home:
            chat = line("2026-01-02T10:20:30Z", "m2", five=410_000)
            row, out = self.check(home, chat=chat)
            self.assertEqual(row.split()[1:3], ["38%", "13%"], out)
            self.assertIn("reload", row)  # the chat's own is still a finding

    def all_of(self, sessions, *more):
        """What --all prints for sessions given as {id: lines}."""
        with tempfile.TemporaryDirectory() as home:
            project = os.path.join(home, "projects", "p")
            os.makedirs(project)
            for name, lines in sessions.items():
                with open(os.path.join(project, name + ".jsonl"), "w") as file:
                    file.write("\n".join(lines) + "\n")
            window = ["--since", "2026-01-02", "--until", "2026-01-02T12:30"]
            return subprocess.run(
                [sys.executable, SCRIPT, "--all", *window, *more],
                capture_output=True,
                text=True,
                env={**os.environ, "CLAUDE_CONFIG_DIR": home},
            ).stdout

    def test_a_scheduled_prompt_says_its_runs_and_its_share_of_the_cost(self):
        out = self.all_of(
            {
                "s": [
                    prompt("2026-01-02T10:00:00Z", "fix the build"),
                    line("2026-01-02T10:00:05Z", "m1", new=750_000),
                    prompt("2026-01-02T11:00:00Z", "any\nprogress?", "scheduled"),
                    line("2026-01-02T11:00:05Z", "m2", new=125_000),
                    prompt("2026-01-02T12:00:00Z", "any\nprogress?", "scheduled"),
                    json.dumps(
                        {
                            **json.loads(prompt("2026-01-02T12:00:02Z", "Summary")),
                            "isCompactSummary": True,
                        }
                    ),
                    line("2026-01-02T12:00:05Z", "m3", new=125_000),
                    prompt("2026-01-02T12:10:00Z", "now land it"),
                    line("2026-01-02T12:10:05Z", "m4", hour=1000, new=250_000),
                ]
            }
        )
        [row] = [text for text in out.splitlines() if "any progress?" in text]
        self.assertEqual(row.split()[:2], ["2", "20%"], out)
        [row] = [text for text in out.splitlines() if " s  p  " in text]
        self.assertIn("  cron  ", row, out)

    def test_a_prompt_typed_during_a_scheduled_run_ends_its_share(self):
        typed = {
            "type": "attachment",
            "timestamp": "2026-01-02T12:01:00Z",
            "attachment": {
                "type": "queued_command",
                "prompt": "land it",
                "origin": {"kind": "human"},
            },
        }
        out = self.all_of(
            {
                "s": [
                    prompt("2026-01-02T12:00:00Z", "progress?", "scheduled"),
                    line("2026-01-02T12:00:05Z", "m1", new=250_000),
                    json.dumps(typed),
                    line("2026-01-02T12:01:05Z", "m2", new=750_000),
                ]
            }
        )
        [row] = [text for text in out.splitlines() if "progress?" in text]
        self.assertEqual(row.split()[:2], ["1", "25%"], out)

    def test_the_time_a_program_puts_before_its_prompt_does_not_part_its_sessions(self):
        out = self.all_of(
            {
                f"run{n}": [
                    prompt(
                        f"2026-01-02T1{n}:00:00Z",
                        f"[at: utc: Fri 2026-01-02T1{n}:00:00Z] Triage.",
                        "x",
                        "sdk-py",
                    ),
                    line(f"2026-01-02T1{n}:00:05Z", f"r{n}", new=250_000),
                ]
                for n in range(3)
            }
        )
        [row] = [text for text in out.splitlines() if text.endswith("  Triage.")]
        self.assertEqual(row.split()[0], "3", out)

    def test_the_last_scheduled_runs_say_what_they_answered(self):
        def answer(at, *parts):
            said = [{"type": "text", "text": p} for p in parts]
            tool = [{"type": "tool_use", "name": "Bash", "input": {}}]
            message = {"role": "assistant", "content": tool + said}
            return json.dumps(
                {"type": "assistant", "timestamp": at, "message": message}
            )

        with tempfile.TemporaryDirectory() as home:
            with open(os.path.join(home, "s.jsonl"), "w") as file:
                for text in (
                    prompt("2026-01-02T10:00:00Z", "progress?", "scheduled"),
                    answer("2026-01-02T10:00:05Z", "Looking.", "No\nchange."),
                    prompt("2026-01-02T10:30:00Z", "thanks"),
                    answer("2026-01-02T10:30:05Z", "Welcome."),
                    prompt("2026-01-02T11:00:00Z", "progress?", "scheduled"),
                    answer("2026-01-02T11:00:05Z", "Fixed it."),
                ):
                    file.write(text + "\n")
            ran = subprocess.run(
                [sys.executable, SCRIPT, "--session", os.path.join(home, "s")]
                + ["--since", "2026-01-02", "--zone", "UTC", "--runs", "5"],
                capture_output=True,
                text=True,
            )
        rows = [text.split(None, 3) for text in ran.stdout.splitlines()[1:]]
        self.assertEqual(
            rows,
            [
                ["01-02", "10:00", "1", "No change."],
                ["01-02", "11:00", "1", "Fixed it."],
            ],
            ran.stderr,
        )

    def test_a_told_cron_comes_back_only_for_runs_after_it(self):
        lines = [
            prompt("2026-01-02T06:00:00Z", "progress?", "scheduled"),
            line("2026-01-02T06:00:05Z", "m1", new=500_000),
            prompt("2026-01-02T12:20:00Z", "fix it"),
            line("2026-01-02T12:20:05Z", "m2", new=500_000, hour=1000),
        ]
        again = [
            prompt("2026-01-02T12:22:00Z", "progress?", "scheduled"),
            line("2026-01-02T12:22:05Z", "m3", new=500_000, hour=1000),
        ]
        with tempfile.TemporaryDirectory() as home:
            told = os.path.join(home, "told.json")
            at = datetime(2026, 1, 2, 7, tzinfo=timezone.utc).timestamp()
            with open(told, "w") as file:
                json.dump({"s": {"cron": at}}, file)
            self.assertNotIn("  cron  ", self.all_of({"s": lines}, "--told", told))
            self.assertIn("  cron  ", self.all_of({"s": lines + again}, "--told", told))

    def test_a_cheap_scheduled_prompt_is_listed_and_not_a_finding(self):
        out = self.all_of(
            {
                "s": [
                    prompt("2026-01-02T12:00:00Z", "fix the build"),
                    line("2026-01-02T12:00:05Z", "m1", new=1_000_000),
                    prompt("2026-01-02T12:10:00Z", "progress?", "scheduled"),
                    line("2026-01-02T12:10:05Z", "m2", read=100_000),
                ]
            }
        )
        self.assertIn("progress?", out)
        self.assertNotIn("  cron  ", out)

    def test_sessions_started_again_and_again_with_one_prompt_are_one_line(self):
        def run(n, entrypoint="sdk-cli"):
            return [
                prompt(f"2026-01-02T1{n}:00:00Z", "Classify these.", "x", entrypoint),
                line(f"2026-01-02T1{n}:00:05Z", f"r{n}", new=250_000),
            ]

        out = self.all_of({f"run{n}": run(n) for n in range(3)})
        [row] = [text for text in out.splitlines() if "Classify these." in text]
        self.assertEqual(row.split()[:2], ["3", "100%"], out)
        out = self.all_of({f"run{n}": run(n, "cli") for n in range(3)})
        self.assertNotIn("Classify these.", out)  # a person started them

    def test_a_session_that_spent_little_has_no_findings(self):
        with tempfile.TemporaryDirectory() as home:
            project = os.path.join(home, "projects", "p")
            os.makedirs(os.path.join(project, "s", "subagents"))
            with open(os.path.join(project, "s.jsonl"), "w") as file:
                file.write(line("2026-01-02T10:00:00Z", "m1", new=1000) + "\n")
            with open(
                os.path.join(project, "s", "subagents", "agent-a.jsonl"), "w"
            ) as file:
                file.write(line("2026-01-02T10:01:00Z", "a1", new=1000) + "\n")
            ran = subprocess.run(
                [sys.executable, SCRIPT, "--all", "--since", "2026-01-02"],
                capture_output=True,
                text=True,
                env={**os.environ, "CLAUDE_CONFIG_DIR": home},
            )
            [row] = [text for text in ran.stdout.splitlines() if " s  " in text]
            self.assertIn(" -  ", row, ran.stdout)

    def test_installing_the_same_prices_twice_changes_nothing(self):
        # A forked worker inherits the parent's prices and installs them again.
        prices, long = dict(t.PRICES), dict(t.LONG)
        given = {
            "opus-5-6": "sonnet-5-6",
            "sonnet-5-6": "haiku-4-5",
            "house-model": "haiku-5-5",
        }
        try:
            t.install(given)
            once = dict(t.PRICES), dict(t.LONG)
            t.install(given)
            self.assertEqual((t.PRICES, t.LONG), once)
            self.assertEqual(t.PRICES["opus-5-6"], prices["sonnet-5-6"])
            self.assertEqual(t.LONG["house-model"], long["haiku-5-5"])
        finally:
            t.install({})
        self.assertEqual((t.PRICES, t.LONG), (prices, long))

    def test_checks_that_overlap_keep_each_others_findings(self):
        with tempfile.TemporaryDirectory() as home:
            told = os.path.join(home, "told.json")
            code = "import sys, token_spend as t\nfor n in range(50): t.mark_told(sys.argv[2], {f'{sys.argv[1]}-{n}': ['opus']}, 1e9)"
            checks = [
                subprocess.Popen(
                    [sys.executable, "-c", code, str(who), told],
                    cwd=HERE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for who in range(6)
            ]
            errors = [check.communicate()[1] for check in checks]
            self.assertEqual(errors, [""] * 6)
            with open(told) as file:
                self.assertEqual(len(json.load(file)), 300)

    def watch(self, *calls, own="own", since=None):
        """Runs the watch from 10:00 on a clock of its own. `calls` are (minutes after, session, file text), written
        when the clock passes them. Returns the minutes it took and what it printed."""
        start = datetime(2026, 1, 2, 10, tzinfo=timezone.utc).timestamp()
        clock, waiting = [start], sorted(calls)
        with tempfile.TemporaryDirectory() as home:
            project = os.path.join(home, "projects", "p")
            os.makedirs(project)
            with open(os.path.join(project, "old.jsonl"), "w") as file:
                file.write(line("2026-01-02T09:59:00Z", "o1", new=1000) + "\n")

            def sleep(seconds):
                clock[0] += seconds
                while waiting and start + waiting[0][0] * 60 <= clock[0]:
                    _, name, text = waiting.pop(0)
                    path = os.path.join(project, name + ".jsonl")
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "a") as file:
                        file.write(text + "\n")

            env = {"CLAUDE_CONFIG_DIR": home, "CLAUDE_CODE_SESSION_ID": own}
            with mock.patch.dict(os.environ, env), io.StringIO() as out:
                with contextlib.redirect_stdout(out):
                    t.watch(since, now=lambda: clock[0], sleep=sleep)
                return (clock[0] - start) / 60, out.getvalue()

    def test_the_watch_waits_an_hour_when_a_session_worked_at_once(self):
        call = line("2026-01-02T10:05:00Z", "c1", new=1000)
        took, said = self.watch((5, "busy", call))
        self.assertEqual(took, 60)
        self.assertIn("1 session", said)
        self.assertIn("--all --since 2026-01-02T10:00:00+00:00", said)

    def test_the_watch_covers_the_time_since_the_check_before_it(self):
        # `old` worked at 09:59, after a check that looked until 09:55.
        since = datetime(2026, 1, 2, 9, 55, tzinfo=timezone.utc).timestamp()
        took, said = self.watch(since=since)
        self.assertEqual(took, 60)
        self.assertIn("--all --since 2026-01-02T09:55:00+00:00", said)

    def test_a_watch_that_is_killed_has_said_what_it_covers(self):
        with tempfile.TemporaryDirectory() as home:
            ran = subprocess.Popen(
                [sys.executable, SCRIPT, "--watch", "--since", "2026-01-02T09:55Z"],
                stdout=subprocess.PIPE,
                text=True,
                env={**os.environ, "CLAUDE_CONFIG_DIR": home},
            )
            late = threading.Timer(5, ran.kill)
            late.start()
            said = ran.stdout.readline()
            late.cancel()
            ran.kill()
            ran.communicate()
            self.assertIn("2026-01-02T09:55:00+00:00", said)

    def test_the_check_says_until_when_it_looked(self):
        with tempfile.TemporaryDirectory() as home:
            _, out = self.check(home)
            self.assertIn("--watch --since 2026-01-02T10:21:00+00:00", out)

    def test_a_finding_told_and_since_fixed_is_not_told_again(self):
        # Told at 10:20:10, after all its waste; four hours on, the window still holds that waste.
        at = datetime(2026, 1, 2, 10, 20, 10, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as home:
            told = os.path.join(home, "told.json")
            with open(told, "w") as file:
                json.dump({"s": {"opus": at}}, file)
            chat = line("2026-01-02T14:20:00Z", "m2", new=100_000)
            row, out = self.check(
                home, "--told", told, until="2026-01-02T14:21", chat=chat
            )
            self.assertIn("  reload  ", row, out)
            self.assertNotIn("opus", row)

    def test_a_finding_told_and_still_true_is_told_again(self):
        # Told at 10:10; its helper made one more call on Opus after that.
        at = datetime(2026, 1, 2, 10, 10, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as home:
            told = os.path.join(home, "told.json")
            with open(told, "w") as file:
                json.dump({"s": {"opus": at}}, file)
            chat = line("2026-01-02T14:20:00Z", "m2", new=500_000)
            row, out = self.check(
                home, "--told", told, until="2026-01-02T14:21", chat=chat
            )
            self.assertIn("  opus  ", row, out)

    def test_the_watch_looks_every_half_hour_after_the_first(self):
        call = line("2026-01-02T12:10:00Z", "c1", new=1000)
        self.assertEqual(self.watch((130, "busy", call))[0], 150)

    def test_the_watch_sees_a_helper_at_work_and_a_model_without_a_price(self):
        call = line("2026-01-02T10:05:00Z", "c1", model="claude-new-9", new=1000)
        self.assertEqual(self.watch((5, "old/subagents/agent-a", call))[0], 60)

    def test_the_watch_ends_after_a_day_when_nothing_worked(self):
        took, said = self.watch(
            (5, "own", line("2026-01-02T10:05:00Z", "w1", new=1000)),  # itself
            (6, "own/subagents/agent-a", line("2026-01-02T10:06:00Z", "w2", new=1000)),
            (7, "old", json.dumps({"type": "mode", "mode": "plan"})),  # no model call
        )
        self.assertEqual(took, 24 * 60)
        self.assertIn("no session", said)

    def test_hours_are_listed_in_the_order_they_happened(self):
        calls = [
            (at, "a", "claude-opus-5-6", (0, 0, 0, 0, 0), (0, 0, 0, 0, 1))
            for at in ("2026-10-25T00:30:00", "2026-10-25T01:30:00")
        ]
        hours = [
            row["hour"] for row in t.analyse(calls, ZoneInfo("Europe/Berlin"))["hours"]
        ]
        self.assertEqual(hours, ["2026-10-25T02+0200", "2026-10-25T02+0100"])


if __name__ == "__main__":
    unittest.main()
