"""Tests for scripts/opencode_go_pool.py.

Run from the repository root:

    python3 -m unittest discover -s skills/opencode-go-pool/tests -v

No network and no real keys: fetch_usage is replaced with a fake that answers
per API key, and every test works in its own temporary directory.
"""
import contextlib
import importlib.util
import io
import itertools
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "opencode_go_pool.py"
spec = importlib.util.spec_from_file_location("opencode_go_pool", SCRIPT)
pool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pool)

FAKE = {}  # api key -> (status, payload); a key missing here is "offline"
CALLS = []  # api keys asked for, in order


def fake_fetch(api_key, timeout=15):
    CALLS.append(api_key)
    return FAKE.get(api_key, (None, "ConnectionError: offline"))


pool.fetch_usage = fake_fetch

DS, MUSE, GK = "deepseek-v4.1-flash", "muse-ember-1.1-free", "grok-4.7"
A = ("opencode-go-a", "A", [DS, MUSE], [GK, DS, MUSE, "gpt-5.6-luna"], [GK], "key-a")
B = ("opencode-go-b", "B", [DS, MUSE], [GK, DS, MUSE], [GK], "key-b")
A0 = (A[0], A[1], [DS], A[3], [GK], "key-a")
B0 = (B[0], B[1], [DS], B[3], [GK], "key-b")  # the same providers without muse
P1, P2 = "oc-go-deepseek-v4.1-flash-1", "oc-go-deepseek-v4.1-flash-2"
M1, M2 = "oc-go-muse-ember-1.1-free-1", "oc-go-muse-ember-1.1-free-2"
MANAGED = "---\nname: x\n# managed-by: opencode-go-pool\n---\nold\n"
LEGACY_STATE = {
    "slots": [
        {"providerId": "opencode-go-a", "profile": "oc-go-1", "slot": 1, "modelId": DS, "providerName": "A", "templateId": "t"},
        {"providerId": "opencode-go-b", "profile": "oc-go-2", "slot": 2, "modelId": DS, "providerName": "B", "templateId": "t"},
    ],
    "cursor": 1, "version": 1, "modelId": DS, "thoughtLevel": "high",
    "slotOf": {"opencode-go-a": 1, "opencode-go-b": 2},
}
DEFAULT_RESET = "2030-01-01T07:00:00.000Z"
RESETS = {"key-a": "2030-01-09T05:58:53.000Z", "key-b": "2030-02-20T11:00:00.000Z"}


def payload(rolling, weekly, monthly, status="ok"):
    """A usage response; a percent of 100 or more reads as rate-limited."""
    def meter(name, percent):
        limited = isinstance(percent, (int, float)) and percent >= 100
        return {"status": "rate-limited" if limited else status, "percent": percent,
                "resetsAt": f"2030-01-01T0{len(name)}:00:00.000Z"}

    return {"usage": {"rolling": meter("rolling", rolling), "weekly": meter("weekly", weekly),
                      "monthly": meter("monthly", monthly)}}


def picks(out):
    return [line.split("\t")[0] for line in out.splitlines()]


def columns(out):
    return [line.split("\t") for line in out.splitlines()]


class Env:
    """One throwaway provider config, agents directory and state file."""

    def __init__(self, directory, providers, state=None, files=None):
        directory.mkdir()
        self.agents = directory / "agents"
        self.config = directory / "provider_config.json"
        self.state = directory / "state.json"
        self.write_config(providers)
        if state is not None:
            self.state.write_text(json.dumps(state))
        if files:
            self.agents.mkdir()
            for name, text in files.items():
                (self.agents / name).write_text(text)

    def write_config(self, providers):
        rules, model_rules = [], []
        for pid, name, personal, order, disabled, key, *rest in providers:
            rules.append({
                "providerId": pid,
                "providerName": name,
                "templateId": rest[0] if rest else "opencode-go-responses",
                "config": {"personalModelIds": personal, "modelOrder": order, "access": {"apiKey": key}},
            })
            model_rules += [{"providerId": pid, "modelId": m, "config": {"enabled": False}} for m in disabled]
        self.config.write_text(json.dumps({"config": {
            "providerConfigRules": {"providerRules": rules},
            "providerOrder": [p[0] for p in providers],
            "modelConfigRules": {"providerModelRules": model_rules},
        }}))

    def run(self, *argv):
        out, err, rc = io.StringIO(), io.StringIO(), 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = pool.main(["--provider-config", str(self.config), "--agents-dir", str(self.agents),
                                "--state", str(self.state), *argv])
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
                if isinstance(exc.code, str):
                    print(exc.code, file=sys.stderr)
        return rc, out.getvalue().strip(), err.getvalue().strip()

    def profiles(self):
        return sorted(p.name for p in self.agents.glob("*.md")) if self.agents.exists() else []

    def snapshot(self):
        return ({p.name: p.read_text() for p in self.agents.glob("*.md")},
                self.state.read_text() if self.state.exists() else None)


class PoolTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ocpool-test-")
        self.root = Path(self._tmp.name)
        self.counter = itertools.count()
        FAKE.clear()
        CALLS.clear()

    def tearDown(self):
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------------

    def env(self, providers=(A, B), state=None, files=None):
        return Env(self.root / f"case{next(self.counter)}", list(providers), state, files)

    def synced(self, providers=(A, B), **kwargs):
        env = self.env(providers, **kwargs)
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err or out)
        return env

    def set_usage(self, a=None, b=None, same_account=False):
        """a= / b= are (status, payload) replies for provider A's / B's key; None leaves it offline.

        Each account gets its own billing-cycle reset unless same_account is set.
        """
        for key, reply in {"key-a": a, "key-b": b}.items():
            if reply is None:
                continue
            status, body = reply
            if status == 200 and isinstance(body, dict):
                body = json.loads(json.dumps(body))
                try:
                    meter = body["usage"]["monthly"]
                    if meter["resetsAt"] == DEFAULT_RESET and not same_account:
                        meter["resetsAt"] = RESETS[key]
                except (KeyError, TypeError):
                    pass  # a deliberately malformed response
            FAKE[key] = (status, body)

    def next(self, env, *args):
        rc, out, err = env.run("next", *args)
        self.assertEqual(rc, 0, err or out)
        return picks(out), out, err

    def assertRefused(self, env, message, *argv):
        before = env.snapshot()
        rc, out, err = env.run(*argv)
        self.assertEqual(rc, 1, out)
        self.assertIn(message, err)
        self.assertEqual(env.snapshot(), before, "a refused command must not change anything")

    def age_cache(self, env, seconds):
        """Pretend the cached usage results are `seconds` older than they are."""
        state = json.loads(env.state.read_text())
        for entry in state["usageCache"].values():
            entry["ts"] -= seconds
        env.state.write_text(json.dumps(state))


class SyncTests(PoolTestCase):
    def test_migrates_the_single_model_state_and_profiles(self):
        files = {"oc-go-1.md": MANAGED, "oc-go-2.md": MANAGED, "deepseek-flash.md": "hand-made\n"}
        env = self.env(state=LEGACY_STATE, files=files)
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(env.profiles(), sorted(["deepseek-flash.md", P1 + ".md", P2 + ".md", M1 + ".md", M2 + ".md"]))
        state = json.loads(env.state.read_text())
        self.assertEqual(state["version"], 3)
        self.assertEqual(state["slotOf"], {"opencode-go-a": 1, "opencode-go-b": 2})
        self.assertEqual(state["levels"], {DS: "high"})  # the old top-level thoughtLevel, now a per-model setting
        self.assertEqual(state["models"][DS]["cursor"], 1)
        self.assertIn("removed stale: oc-go-1, oc-go-2", out)
        self.assertEqual((env.agents / "deepseek-flash.md").read_text(), "hand-made\n")
        muse = (env.agents / (M1 + ".md")).read_text()
        self.assertIn(f"model: opencode-go-a/{MUSE}", muse)
        self.assertIn("thoughtLevel: enabled", muse)  # the built-in default for a model without a setting
        self.assertIn("thoughtLevel: high", (env.agents / (P1 + ".md")).read_text())

    def test_oldest_state_format_migrates(self):
        oldest = {"slots": [{"providerId": "opencode-go-a", "profile": "oc-go-1"},
                            {"providerId": "opencode-go-b", "profile": "oc-go-2"}], "cursor": 0}
        env = self.env(state=oldest)
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(env.state.read_text())["slotOf"], {"opencode-go-a": 1, "opencode-go-b": 2})

    def test_next_works_before_the_first_sync_on_the_old_names(self):
        oldest = {"slots": [{"providerId": "opencode-go-a", "profile": "oc-go-1"},
                            {"providerId": "opencode-go-b", "profile": "oc-go-2"}], "cursor": 0}
        env = self.env(state=oldest)
        self.assertEqual(self.next(env, "1", "--by", "rr")[0], ["oc-go-1"])

    def test_plain_sync_covers_every_enabled_model_and_is_idempotent(self):
        env = self.synced()
        self.assertEqual(env.profiles(), sorted([P1 + ".md", P2 + ".md", M1 + ".md", M2 + ".md"]))
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("written:", out)
        self.assertNotIn("removed stale:", out)

    def test_single_model_sync_leaves_the_other_models_alone(self):
        env = self.synced((A0, B0))
        self.assertEqual(env.profiles(), sorted([P1 + ".md", P2 + ".md"]))
        env.write_config([A, B])  # muse gets enabled
        rc, out, err = env.run("sync", "--model", MUSE)
        self.assertEqual(rc, 0, err)
        self.assertEqual(env.profiles(), sorted([P1 + ".md", P2 + ".md", M1 + ".md", M2 + ".md"]))
        self.assertIn("unchanged: deepseek-v4.1-flash", out)

    def test_model_sync_leaves_other_models_profiles_alone_when_state_was_lost(self):
        env = self.synced()
        before = {name: (env.agents / name).read_text() for name in env.profiles()}
        env.state.unlink()
        env.write_config([B, A])  # and the provider order changed since
        rc, out, err = env.run("sync", "--model", MUSE, "--thought-level", "enabled")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("removed stale", out)
        self.assertEqual({name: (env.agents / name).read_text() for name in env.profiles()}, before)

    def test_slot_numbers_survive_a_lost_state_file(self):
        env = self.synced()
        before = {name: (env.agents / name).read_text() for name in env.profiles()}
        env.state.unlink()
        env.write_config([B, A])  # numbering by config order alone would now swap 1 and 2
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual({name: (env.agents / name).read_text() for name in env.profiles()}, before)
        self.assertEqual(json.loads(env.state.read_text())["slotOf"], {"opencode-go-a": 1, "opencode-go-b": 2})

    def test_model_disabled_everywhere_is_retired(self):
        env = self.synced()
        env.write_config([A0, B0])
        env.run("sync")
        self.assertEqual(env.profiles(), sorted([P1 + ".md", P2 + ".md"]))
        self.assertNotIn(MUSE, json.loads(env.state.read_text())["models"])

    def test_provider_keeps_its_slot_number_after_leaving_and_returning(self):
        env = self.synced((A0, B0))
        env.write_config([B0])
        env.run("sync")
        self.assertEqual(env.profiles(), [P2 + ".md"])
        env.write_config([A0, B0])
        env.run("sync")
        self.assertEqual(env.profiles(), sorted([P1 + ".md", P2 + ".md"]))

    def test_refuses_a_model_no_enabled_provider_offers(self):
        env = self.synced()
        self.assertRefused(env, "enabled models: deepseek-v4.1-flash, muse-ember-1.1-free", "sync", "--model", GK)
        # Listed in the provider's catalogue (modelOrder) but never enabled.
        self.assertRefused(env, "no enabled OpenCode Go provider offers gpt-5.6-luna", "sync", "--model", "gpt-5.6-luna")

    def test_status_lists_every_model(self):
        env = self.synced()
        rc, out, err = env.run("status")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines(), [
            f"model {DS}  thought level: high  pool: 2",
            f"* {P1}: opencode-go-a (A)",
            f"  {P2}: opencode-go-b (B)",
            f"model {MUSE}  thought level: enabled  pool: 2",
            f"* {M1}: opencode-go-a (A)",
            f"  {M2}: opencode-go-b (B)",
        ])


class ThoughtLevelTests(PoolTestCase):
    # ZCode refuses to start a subagent whose profile has no thoughtLevel, so every
    # written profile carries one: an explicit --thought-level, else the remembered
    # setting, else the built-in default for the model.
    def migrated(self):
        files = {"oc-go-1.md": MANAGED, "oc-go-2.md": MANAGED}
        return self.synced(state=LEGACY_STATE, files=files)

    def test_is_set_for_one_model_only(self):
        env = self.migrated()
        rc, out, err = env.run("sync", "--model", MUSE, "--thought-level", "max")
        self.assertEqual(rc, 0, err)
        self.assertIn("thoughtLevel: max", (env.agents / (M1 + ".md")).read_text())
        self.assertIn("unchanged: deepseek-v4.1-flash", out)
        env.run("sync")  # a plain sync keeps it
        self.assertIn("thoughtLevel: max", (env.agents / (M1 + ".md")).read_text())
        self.assertIn("thoughtLevel: high", (env.agents / (P1 + ".md")).read_text())

    def test_none_returns_to_the_built_in_default(self):
        env = self.migrated()
        env.run("sync", "--model", MUSE, "--thought-level", "max")
        rc, out, err = env.run("sync", "--model", MUSE, "--thought-level", "none")
        self.assertEqual(rc, 0, err)
        self.assertIn("thoughtLevel: enabled", (env.agents / (M1 + ".md")).read_text())
        self.assertNotIn(MUSE, json.loads(env.state.read_text())["levels"])

    def test_blank_level_is_refused_and_none_tolerates_surrounding_space(self):
        env = self.migrated()
        env.run("sync", "--model", MUSE, "--thought-level", "max")
        self.assertRefused(env, "--thought-level needs a level", "sync", "--model", MUSE, "--thought-level", " \t ")
        rc, out, err = env.run("sync", "--model", MUSE, "--thought-level", " none ")
        self.assertEqual(rc, 0, err)
        self.assertIn("thoughtLevel: enabled", (env.agents / (M1 + ".md")).read_text())
        self.assertNotIn(MUSE, json.loads(env.state.read_text())["levels"])

    def test_needs_a_model(self):
        env = self.migrated()
        self.assertRefused(env, "pass --model", "sync", "--thought-level", "high")

    def test_model_without_a_level_gets_no_profiles_until_one_is_set(self):
        env = self.env([("opencode-go-a", "A", ["mystery-7"], ["mystery-7"], [], "k")])
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(env.profiles(), [])
        self.assertIn("skipped: mystery-7 has no thought level", out)
        self.assertIn("sync --model mystery-7 --thought-level <level>", out)
        rc, out, err = env.run("sync", "--model", "mystery-7", "--thought-level", "max")
        self.assertEqual(rc, 0, err)
        self.assertEqual(env.profiles(), ["oc-go-mystery-7-1.md"])
        self.assertIn("thoughtLevel: max", (env.agents / "oc-go-mystery-7-1.md").read_text())

    def test_every_written_profile_carries_a_level(self):
        env = self.synced()
        for name in env.profiles():
            with self.subTest(profile=name):
                frontmatter = (env.agents / name).read_text().split("---")[1]
                self.assertRegex(frontmatter, r"(?m)^thoughtLevel: \S+")


class RankingTests(PoolTestCase):
    def test_most_left_in_the_tightest_window_goes_first(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        self.assertEqual(self.next(env, "1")[0], [P1])

    def test_tie_goes_to_the_most_monthly_left(self):
        env = self.synced()
        self.set_usage(a=(200, payload(40, 20, 60)), b=(200, payload(40, 10, 10)))
        self.assertEqual(self.next(env, "1")[0], [P2])

    def test_nearly_exhausted_account_is_demoted(self):
        env = self.synced()
        self.set_usage(a=(200, payload(97, 31, 29)), b=(200, payload(50, 20, 10)))
        picked, out, err = self.next(env, "1")
        self.assertEqual(picked, [P2])
        self.assertIn(f"{P1}: low on allowance", err)

    def test_reserve_decides_what_counts_as_nearly_exhausted(self):
        env = self.synced()
        self.set_usage(a=(200, payload(97, 31, 29)), b=(401, "HTTP 401: Unauthorized"))
        # 3% left in rolling is 0.6 monthly-equivalent points, under the default reserve of 5,
        # so the unknown account goes first...
        self.assertEqual(self.next(env, "2")[0], [P2, P1])
        # ...and healthy enough with a lower reserve.
        env = self.synced()
        self.set_usage(a=(200, payload(97, 31, 29)), b=(401, "HTTP 401: Unauthorized"))
        self.assertEqual(self.next(env, "2", "--reserve", "0.5")[0], [P1, P2])

    # Windows hold different shares of the monthly allowance: rolling 20%, weekly 50%,
    # monthly 100%. Remaining percents are compared in monthly-equivalent points, so a
    # well-used weekly or monthly window does not outweigh a fresh rolling window.
    def test_rolling_is_weighted_by_its_share_of_the_monthly_allowance(self):
        env = self.synced()
        # A: 69% left weekly (34.5 points), 70% left monthly (70), 100% left rolling (20) -> capacity 20.
        # B: nothing used -> capacity 20. They are equally full in real capacity, so they take turns
        # (B first only because the tie-break still gives the most monthly left the first pick).
        self.set_usage(a=(200, payload(0, 31, 30)), b=(200, payload(0, 0, 0)))
        self.assertEqual([self.next(env, "1")[0][0] for _ in range(4)], [P2, P1, P2, P1])

    def test_a_used_weekly_window_alone_does_not_demote_an_account(self):
        env = self.synced()
        # A has 10% left in rolling (2 points); B has 30% left in rolling (6 points) even
        # though B's weekly and monthly are untouched: rolling is the tighter window.
        self.set_usage(a=(200, payload(90, 0, 0)), b=(200, payload(70, 0, 0)))
        self.assertEqual(self.next(env, "1")[0], [P2])

    def test_rolling_is_five_times_heavier_than_the_same_percent_of_monthly(self):
        env = self.synced()
        # A has 60% left monthly (60 points) but only 40% left rolling (8 points).
        # B has 50% left monthly (50 points) and 70% left rolling (14 points).
        # B has more real capacity, though raw percents would favour A.
        self.set_usage(a=(200, payload(60, 0, 40)), b=(200, payload(30, 0, 50)))
        self.assertEqual(self.next(env, "1")[0], [P2])

    def test_tolerance_is_measured_in_monthly_equivalent_points(self):
        env = self.synced()
        self.set_usage(a=(200, payload(0, 0, 0)), b=(200, payload(20, 0, 0)))  # 4 points apart: 20 vs 16
        self.assertEqual([self.next(env, "1")[0][0] for _ in range(3)], [P1, P1, P1])
        env = self.synced()
        self.set_usage(a=(200, payload(0, 0, 0)), b=(200, payload(20, 0, 0)))
        self.assertEqual([self.next(env, "1", "--tolerance", "4")[0][0] for _ in range(2)], [P1, P2])

    def test_rate_limited_account_is_skipped(self):
        env = self.synced()
        self.set_usage(a=(200, payload(100, 31, 29)), b=(200, payload(50, 20, 10)))
        picked, out, err = self.next(env, "2")
        self.assertEqual(picked, [P2, P2])
        self.assertIn(f"{P1}: skipped, rate-limited", err)

    def test_each_gives_one_pick_per_account_that_is_not_rate_limited(self):
        env = self.synced()
        self.set_usage(a=(200, payload(100, 31, 29)), b=(200, payload(50, 20, 10)))
        self.assertEqual(self.next(env, "each")[0], [P2])
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        self.assertEqual(self.next(env, "each")[0], [P1, P2])

    def test_count_above_the_pool_size_cycles_in_rank_order(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        self.assertEqual(self.next(env, "3")[0], [P1, P2, P1])

    def test_unreadable_usage_ranks_after_healthy_accounts(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(401, "HTTP 401: Unauthorized"))
        picked, out, err = self.next(env, "2")
        self.assertEqual(picked, [P1, P2])
        self.assertIn(f"{P2}: usage unknown (HTTP 401: Unauthorized)", err)

    def test_unreadable_usage_ranks_before_a_nearly_exhausted_account(self):
        env = self.synced()
        self.set_usage(a=(200, payload(97, 31, 29)), b=(401, "HTTP 401: Unauthorized"))
        self.assertEqual(self.next(env, "2")[0], [P2, P1])

    def test_offline_falls_back_to_least_recently_used(self):
        env = self.synced()
        picked, out, err = self.next(env, "2")
        self.assertEqual(picked, [P1, P2])
        self.assertIn("usage unknown", err)

    def test_every_account_rate_limited_is_an_error(self):
        env = self.synced()
        self.set_usage(a=(200, payload(100, 5, 5)), b=(200, payload(5, 5, 100)))
        rc, out, err = env.run("next", "1")
        self.assertEqual(rc, 1)
        self.assertIn(f"every account offering {DS} is rate-limited", err)
        self.assertIn("resets:", err)

    def test_reset_time_named_is_the_one_that_frees_the_account(self):
        env = self.synced()
        self.set_usage(a=(200, payload(5, 5, 100)), b=(200, payload(50, 20, 10)))  # only A's month is spent
        picked, out, err = self.next(env, "1")
        self.assertEqual(picked, [P2])
        self.assertIn(f"{P1}: skipped, rate-limited (resets at {RESETS['key-a']})", err)
        env = self.synced()
        self.set_usage(a=(200, payload(5, 5, 100)), b=(200, payload(5, 5, 100)))
        rc, out, err = env.run("next", "1")
        self.assertEqual(rc, 1)
        self.assertIn(f"(resets: {P1} at {RESETS['key-a']}, {P2} at {RESETS['key-b']})", err)

    def test_equal_usage_alternates(self):
        env = self.synced()
        self.set_usage(a=(200, payload(10, 10, 10)), b=(200, payload(10, 10, 10)))
        seq = self.next(env, "1")[0] + self.next(env, "1")[0] + self.next(env, "1")[0]
        self.assertEqual(seq, [P1, P2, P1])

    # Usage comes in whole percents and lags behind running subagents, so without the
    # tolerance the least used of a few similar accounts would be picked every time.
    def test_similar_usage_takes_turns_instead_of_using_one_account_only(self):
        env = self.synced()
        self.set_usage(a=(200, payload(10, 10, 10)), b=(200, payload(13, 13, 13)))
        self.assertEqual([self.next(env, "1")[0][0] for _ in range(4)], [P1, P2, P1, P2])

    def test_accounts_at_the_default_tolerance_take_turns(self):
        env = self.synced()
        # 10% vs 20% used in rolling (weekly/monthly untouched) is 18 vs 16 points: 2 apart,
        # exactly the default tolerance, so they count as equally full.
        self.set_usage(a=(200, payload(10, 10, 10)), b=(200, payload(20, 20, 20)))
        self.assertEqual([self.next(env, "1")[0][0] for _ in range(2)], [P1, P2])

    def test_an_account_with_clearly_more_room_still_goes_first(self):
        env = self.synced()
        # 10% vs 30% used in rolling is 18 vs 14 points: 4 apart, beyond the default tolerance.
        self.set_usage(a=(200, payload(10, 10, 10)), b=(200, payload(30, 30, 30)))
        self.assertEqual([self.next(env, "1")[0][0] for _ in range(3)], [P1, P1, P1])

    def test_tolerance_decides_what_counts_as_similar(self):
        env = self.synced()
        self.set_usage(a=(200, payload(10, 10, 10)), b=(200, payload(30, 30, 30)))  # 4 points apart
        self.assertEqual([self.next(env, "1", "--tolerance", "4")[0][0] for _ in range(2)], [P1, P2])
        env = self.synced()
        self.set_usage(a=(200, payload(10, 10, 10)), b=(200, payload(13, 13, 13)))
        self.assertEqual([self.next(env, "1", "--tolerance", "0")[0][0] for _ in range(3)], [P1, P1, P1])

    def test_nearly_exhausted_accounts_also_take_turns(self):
        env = self.synced()
        self.set_usage(a=(200, payload(96, 10, 10)), b=(200, payload(97, 10, 10)))  # 4% and 3% left this rolling window
        self.assertEqual([self.next(env, "1")[0][0] for _ in range(3)], [P1, P2, P1])

    def test_a_less_full_account_waits_until_the_others_have_caught_up(self):
        c = ("opencode-go-c", "C", [DS], [DS], [GK], "key-c")
        env = self.synced((A, B, c))
        self.set_usage(a=(200, payload(10, 10, 10)), b=(200, payload(12, 12, 12)))
        FAKE["key-c"] = (200, payload(30, 30, 30))
        self.assertEqual([self.next(env, "1")[0][0] for _ in range(4)], [P1, P2, P1, P2])  # C has clearly less room, so it waits
        self.set_usage(a=(200, payload(26, 26, 26)), b=(200, payload(27, 27, 27)))
        self.assertEqual(self.next(env, "3", "--refresh")[0], ["oc-go-deepseek-v4.1-flash-3", P1, P2])  # C's turn first

    def test_recency_memory_spans_models(self):
        env = self.synced()
        self.set_usage(a=(200, payload(10, 10, 10)), b=(200, payload(10, 10, 10)))
        self.next(env, "1")
        self.next(env, "1")
        self.next(env, "1")  # ends on provider A
        self.assertEqual(self.next(env, "1", "--model", MUSE)[0], [M2])

    def test_round_robin_ignores_usage_and_the_network(self):
        env = self.synced()
        self.set_usage(a=(200, payload(97, 31, 29)), b=(200, payload(50, 20, 10)))
        first = self.next(env, "1", "--by", "rr")
        seq = first[0] + self.next(env, "1", "--by", "rr")[0] + self.next(env, "1", "--by", "rr")[0]
        self.assertEqual(seq, [P1, P2, P1])
        self.assertEqual(CALLS, [])

    def test_output_columns(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        picked, out, err = self.next(env, "1", "--model", MUSE)
        self.assertEqual(picked, [M1])
        self.assertEqual(columns(out), [[M1, "opencode-go-a", MUSE, "A", "used r=1% w=31% m=29%"]])
        picked, out, err = self.next(env, "1", "--by", "rr")
        self.assertEqual(columns(out)[0][4], "round-robin")

    def test_model_flag_selects_the_model(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        self.assertEqual(self.next(env, "2", "--model", MUSE)[0], [M1, M2])

    def test_errors_name_the_fix(self):
        env = self.synced()
        rc, out, err = env.run("next", "1", "--model", GK)
        self.assertEqual(rc, 1)
        self.assertIn("no pool for grok-4.7", err)
        rc, out, err = env.run("next", "abc")
        self.assertEqual(rc, 1)
        self.assertIn("number or 'each'", err)
        rc, out, err = self.env((A,)).run("next")
        self.assertEqual(rc, 1)
        self.assertIn("run `sync` first", err)

    def test_warns_when_providers_look_like_one_account(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)), same_account=True)
        picked, out, err = self.next(env, "1")
        self.assertIn("most likely one OpenCode Go account", err)
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        self.assertNotIn("most likely one OpenCode Go account", self.next(env, "1")[2])


class UsageCacheTests(PoolTestCase):
    def test_a_result_is_reused_for_a_minute_and_refresh_forces_a_request(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        self.next(env, "1")
        self.assertEqual(sorted(CALLS), ["key-a", "key-b"])
        self.next(env, "1")
        self.assertEqual(len(CALLS), 2)
        self.next(env, "1", "--refresh")
        self.assertEqual(len(CALLS), 4)

    def test_an_expired_result_is_fetched_again(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        self.next(env, "1")
        self.age_cache(env, pool.USAGE_CACHE_TTL + 1)
        self.next(env, "1")
        self.assertEqual(len(CALLS), 4)

    def test_a_rejected_key_is_not_requeried_on_every_call(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(401, "HTTP 401: Unauthorized"))
        self.next(env, "2")
        self.next(env, "2")
        self.assertEqual(CALLS.count("key-b"), 1)
        self.age_cache(env, pool.USAGE_CACHE_TTL + 1)
        self.next(env, "2")
        self.assertEqual(CALLS.count("key-b"), 2)

    def test_a_rate_limited_reply_is_held_longer(self):
        env = self.synced()
        self.set_usage(a=(429, "HTTP 429: Too Many Requests"), b=(200, payload(50, 20, 10)))
        self.next(env, "2")
        self.age_cache(env, pool.USAGE_CACHE_TTL + 1)
        self.next(env, "2")
        self.assertEqual(CALLS.count("key-a"), 1, "a 429 must not be retried after a minute")
        self.age_cache(env, pool.RATE_LIMIT_BACKOFF)
        self.next(env, "2")
        self.assertEqual(CALLS.count("key-a"), 2)

    def test_usage_shares_the_cache(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        env.run("usage")
        env.run("usage", "--json")
        self.assertEqual(sorted(CALLS), ["key-a", "key-b"])
        env.run("usage", "--refresh")
        self.assertEqual(len(CALLS), 4)


class UsageCommandTests(PoolTestCase):
    def test_lists_every_account_with_its_slot_and_windows(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)))
        rc, out, err = env.run("usage")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines(), [
            "slot 1  opencode-go-a (A)",
            f"  rolling    1% used  status=ok  resetsAt=2030-01-01T07:00:00.000Z",
            f"  weekly    31% used  status=ok  resetsAt=2030-01-01T06:00:00.000Z",
            f"  monthly   29% used  status=ok  resetsAt={RESETS['key-a']}",
            "slot 2  opencode-go-b (B)",
            "  error: ConnectionError: offline",
        ])
        self.assertNotIn("most likely one OpenCode Go account", err)

    def test_json_carries_slot_and_profiles_per_account(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)))
        rc, out, err = env.run("usage", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data[0]["slot"], 1)
        self.assertEqual(data[0]["profiles"], [P1, M1])
        self.assertEqual(data[0]["usage"]["monthly"]["percent"], 29)
        self.assertIn("error", data[1])

    def test_works_before_the_first_sync(self):
        env = self.env()
        self.set_usage(a=(200, payload(1, 31, 29)))
        rc, out, err = env.run("usage")
        self.assertEqual(rc, 0, err)
        self.assertIn("opencode-go-a (opencode-go-a)", out)

    def test_lists_only_providers_that_are_still_configured(self):
        env = self.synced()
        env.write_config([B])  # A was removed from ZCode, but keeps its slot number in the state
        rc, out, err = env.run("usage")
        self.assertEqual(rc, 0, err)
        self.assertEqual([line for line in out.splitlines() if "opencode-go-" in line],
                         ["slot 2  opencode-go-b (B)"])


class SafetyTests(PoolTestCase):
    def test_refuses_to_overwrite_a_profile_it_does_not_manage(self):
        env = self.synced()
        (env.agents / (M2 + ".md")).write_text("---\nname: mine\n---\nmine\n")
        self.assertRefused(env, "refusing to overwrite", "sync")

    def test_unmanaged_lookalike_is_kept_and_the_legacy_profile_retired(self):
        files = {"oc-go-7.md": "---\nname: oc-go-7\n---\nmine\n", "oc-go-1.md": MANAGED}
        env = self.synced(files=files)
        self.assertEqual(env.profiles(), sorted(["oc-go-7.md", P1 + ".md", P2 + ".md", M1 + ".md", M2 + ".md"]))
        self.assertEqual((env.agents / "oc-go-7.md").read_text(), "---\nname: oc-go-7\n---\nmine\n")

    def test_orphan_is_swept_even_without_state(self):
        env = self.env((A,))
        env.agents.mkdir()
        (env.agents / (P1 + ".md")).write_text(MANAGED)
        (env.agents / (P2 + ".md")).write_text(MANAGED)  # its provider is gone and state never existed
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(env.profiles(), sorted([P1 + ".md", M1 + ".md"]))
        self.assertIn(f"removed stale: {P2}", out)

    def test_two_models_with_the_same_profile_name_are_refused(self):
        env = self.env([("opencode-go-a", "A", ["a/b", "a b"], ["a/b", "a b"], [], "k")])
        self.assertRefused(env, "same profile name", "sync")

    def test_unusual_model_ids_are_slugified(self):
        model = "Vendor/Model:X"
        env = self.env([("opencode-go-a", "A", [model], [model], [], "k")])
        rc, out, err = env.run("sync", "--model", model, "--thought-level", "enabled")
        self.assertEqual(rc, 0, err)
        self.assertEqual(env.profiles(), ["oc-go-vendor-model-x-1.md"])

    def test_provider_without_an_enabled_model_and_other_providers_are_ignored(self):
        other = ("other-provider", "Other", [DS], [DS], [], "k", "other-template")
        env = self.synced([other, ("opencode-go-a", "A", [], [], [], "k")])
        self.assertEqual(env.profiles(), [])


class ConcurrencyTests(PoolTestCase):
    # Each subprocess replaces the usage call with one that takes 0.4 s, so every process
    # is inside its load -> save window at the same time. Racing without the state lock,
    # they all read the same state and all pick the same account; with it they take turns.
    SLOW_NEXT = """
import importlib.util, sys, time
spec = importlib.util.spec_from_file_location("opencode_go_pool", sys.argv[1])
pool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pool)

def slow_fetch(key, timeout=15):
    time.sleep(0.4)
    meter = {"status": "ok", "percent": 50, "resetsAt": "2030-01-01T00:00:00.000Z"}
    return 200, {"usage": {"rolling": meter, "weekly": meter, "monthly": meter}}

pool.fetch_usage = slow_fetch
sys.exit(pool.main(sys.argv[2:]))
"""

    def test_parallel_next_calls_do_not_lose_each_others_picks(self):
        env = self.synced()
        command = [sys.executable, "-c", self.SLOW_NEXT, str(SCRIPT), "--provider-config", str(env.config),
                   "--agents-dir", str(env.agents), "--state", str(env.state), "next", "1", "--model", DS]
        procs = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for _ in range(6)]
        outputs = [proc.communicate()[0] for proc in procs]
        got = sorted(line.split("\t")[0] for out in outputs for line in out.splitlines())
        self.assertEqual(got, sorted([P1] * 3 + [P2] * 3))


class StateRobustnessTests(PoolTestCase):
    OLDEST = {"slots": [{"providerId": "opencode-go-a", "profile": "oc-go-1"},
                        {"providerId": "opencode-go-b", "profile": "oc-go-2"}], "cursor": 0}

    def test_status_reads_the_oldest_state_format(self):
        rc, out, err = self.env(state=self.OLDEST).run("status")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines()[1:], ["* oc-go-1: opencode-go-a (opencode-go-a)",
                                                "  oc-go-2: opencode-go-b (opencode-go-b)"])

    def test_bad_numbers_and_records_are_dropped_not_fatal(self):
        raw = {"cursor": "abc", "picked": {"opencode-go-a": "x"}, "slotOf": {"opencode-go-a": "1"},
               "slots": [{"providerId": "opencode-go-a", "profile": "oc-go-1", "slot": "abc"}, {}, "junk",
                         {"profile": "oc-go-2"}]}
        rc, out, err = self.env(state=raw).run("status")
        self.assertEqual(rc, 0, err)
        env = self.env(state=raw)
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(env.state.read_text())["slotOf"], {"opencode-go-a": 1, "opencode-go-b": 2})

    def test_oldest_state_keeps_its_thought_level_when_it_has_no_slots(self):
        raw = {"version": 1, "slots": [], "modelId": DS, "thoughtLevel": "max"}
        env = self.env((A0,), state=raw)
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(env.state.read_text())["levels"], {DS: "max"})
        self.assertIn("thoughtLevel: max", (env.agents / (P1 + ".md")).read_text())

    def test_huge_or_non_finite_numbers_and_negative_slots_are_dropped_not_fatal(self):
        raw = {"slotOf": {"opencode-go-a": 10 ** 400}, "models": {DS: {"slots": [
            {"providerId": "opencode-go-a", "profile": P1, "slot": float("nan")},
            {"providerId": "opencode-go-b", "profile": P2, "slot": -2}]}}}
        env = self.env(state=raw)
        rc, out, err = env.run("status")
        self.assertEqual(rc, 0, err)
        self.assertIn(f"* {P1}: opencode-go-a (opencode-go-a)", out)
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(env.state.read_text())["slotOf"], {"opencode-go-a": 1, "opencode-go-b": 2})

    def test_unreadable_state_file_is_a_clean_error(self):
        env = self.env()
        env.state.write_text("{not json")
        rc, out, err = env.run("status")
        self.assertEqual(rc, 1)
        self.assertIn("cannot read", err)

    def test_nothing_enabled_removes_the_profiles_but_keeps_settings(self):
        env = self.synced()
        env.run("sync", "--model", DS, "--thought-level", "max")
        env.write_config([])  # no OpenCode Go provider at all
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(env.profiles(), [])
        self.assertIn("managed profiles were removed", out)
        state = json.loads(env.state.read_text())
        self.assertEqual(state["levels"], {DS: "max"})
        self.assertEqual(state["slotOf"], {"opencode-go-a": 1, "opencode-go-b": 2})
        env.write_config([A, B])
        env.run("sync")
        self.assertEqual(env.profiles(), sorted([P1 + ".md", P2 + ".md", M1 + ".md", M2 + ".md"]))
        self.assertIn("thoughtLevel: max", (env.agents / (P1 + ".md")).read_text())


class ConfigRobustnessTests(PoolTestCase):
    def test_malformed_config_shapes_are_clean_errors(self):
        for bad in ([], {"config": []}, {"config": {"providerConfigRules": []}},
                    {"config": {"providerConfigRules": {"providerRules": {}}}},
                    {"config": {"providerConfigRules": {"providerRules": ["x"]}}},
                    {"config": {"modelConfigRules": {"providerModelRules": "x"}}}):
            with self.subTest(config=bad):
                env = self.env()
                env.config.write_text(json.dumps(bad))
                for command in ("sync", "usage"):
                    rc, out, err = env.run(command)
                    self.assertEqual(rc, 1, f"{command}: {out}")
                    self.assertIn("provider config", err)

    def test_personal_model_ids_given_as_a_string_do_not_become_single_character_models(self):
        env = self.env()
        config = json.loads(env.config.read_text())
        config["config"]["providerConfigRules"]["providerRules"][0]["config"]["personalModelIds"] = DS
        env.config.write_text(json.dumps(config))
        self.assertEqual(pool.discover_providers(env.config)[0]["models"], [])

    def test_a_model_rule_with_enabled_false_wins_over_the_enabled_list(self):
        provider = ("opencode-go-a", "A", [DS], [DS], [DS], "k")  # listed as personal, but ruled off
        env = self.env([provider])
        self.assertRefused(env, "enabled models: none", "sync", "--model", DS)

    def test_a_model_rule_with_enabled_false_wins_whatever_the_rule_order(self):
        env = self.env()
        config = json.loads(env.config.read_text())
        rules = [{"providerId": "opencode-go-a", "modelId": DS, "config": {"enabled": on}} for on in (False, True)]
        for order in (rules, rules[::-1]):
            config["config"]["modelConfigRules"]["providerModelRules"] = order
            env.config.write_text(json.dumps(config))
            self.assertEqual(pool.discover_providers(env.config)[0]["models"], [MUSE])

    def test_duplicate_provider_ids_do_not_drift_slot_numbers(self):
        env = self.synced([A, A])
        self.assertEqual(env.profiles(), sorted([P1 + ".md", M1 + ".md"]))
        env.run("sync")
        self.assertEqual(env.profiles(), sorted([P1 + ".md", M1 + ".md"]))
        self.assertEqual(json.loads(env.state.read_text())["slotOf"], {"opencode-go-a": 1})

    def test_key_lookup_and_discovery_agree_on_which_providers_are_opencode_go(self):
        custom = ("custom-pid", "opencode-go", [DS], [DS], [], "secret-key", "other-template")
        env = self.env([custom])
        self.assertEqual([p["providerId"] for p in pool.discover_providers(env.config)], ["custom-pid"])
        self.assertEqual(list(pool.provider_api_keys(env.config)), ["custom-pid"])


class ProfileHardeningTests(PoolTestCase):
    def test_invalid_utf8_in_a_managed_profile_is_rewritten_not_fatal(self):
        env = self.synced()
        (env.agents / (P2 + ".md")).write_bytes(MANAGED.encode() + b"\xff\xfe")
        env.write_config([B])  # and provider A's profiles become stale in the same sync
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(env.profiles(), sorted([P2 + ".md", M2 + ".md"]))
        self.assertIn("thoughtLevel: high", (env.agents / (P2 + ".md")).read_text())
        self.assertIn(f"removed stale: {P1}", out)

    def test_newlines_cannot_inject_frontmatter_keys(self):
        model = "line1\nthoughtLevel: low"
        env = self.env([("opencode-go-a", "A", [model], [model], [], "k")])
        rc, out, err = env.run("sync", "--model", model, "--thought-level", "high\nmodel: evil")
        self.assertEqual(rc, 0, err)
        text = (env.agents / "oc-go-line1-thoughtlevel-low-1.md").read_text()
        self.assertEqual([line for line in text.splitlines() if line.startswith("thoughtLevel:")],
                         ["thoughtLevel: high model: evil"])
        self.assertEqual([line for line in text.splitlines() if line.startswith("model:")],
                         ["model: opencode-go-a/line1 thoughtLevel: low"])

    def test_backslash_in_a_provider_name_is_escaped_in_the_description(self):
        env = self.env([("opencode-go-a", "Back\\slash", [DS], [DS], [], "k")])
        rc, out, err = env.run("sync", "--model", DS)
        self.assertEqual(rc, 0, err)
        self.assertIn('description: "OpenCode Go pool: deepseek-v4.1-flash on Back\\\\slash (opencode-go-a), slot 1."',
                      (env.agents / (P1 + ".md")).read_text())


class UsageRobustnessTests(PoolTestCase):
    def test_malformed_usage_response_counts_as_unknown_usage(self):
        env = self.synced()
        self.set_usage(a=(200, {"usage": []}), b=(200, payload(50, 20, 10)))
        picked, out, err = self.next(env, "2")
        self.assertEqual(picked, [P2, P1])
        self.assertIn(f"{P1}: usage unknown (malformed usage response", err)
        rc, out, err = env.run("usage")
        self.assertIn("error: malformed usage response", out)

    def test_a_window_without_a_percent_ranks_as_unknown_and_prints_a_question_mark(self):
        env = self.synced()
        blank = {"status": "ok"}
        self.set_usage(a=(200, {"usage": {"rolling": blank, "weekly": blank, "monthly": blank}}),
                       b=(200, payload(50, 20, 10)))
        picked, out, err = self.next(env, "2")
        self.assertEqual(picked, [P2, P1])
        self.assertIn("r=? w=? m=?", out)
        rc, out, err = env.run("usage")
        self.assertIn("rolling     ? used", out)

    def test_damaged_cache_entries_are_dropped(self):
        env = self.synced()
        self.set_usage(a=(200, payload(1, 31, 29)), b=(200, payload(50, 20, 10)))
        self.next(env, "1")

        def check_refetched(mutate):
            state = json.loads(env.state.read_text())
            for entry in state["usageCache"].values():
                mutate(entry)
            env.state.write_text(json.dumps(state))
            CALLS.clear()
            self.next(env, "1")
            self.assertEqual(sorted(CALLS), ["key-a", "key-b"], "a damaged entry must be fetched again")

        check_refetched(lambda entry: entry.update(ts="abc"))
        # A timestamp from the future would never expire by itself.
        check_refetched(lambda entry: entry.update(ts=entry["ts"] + 3600))
        check_refetched(lambda entry: entry["windows"].pop("weekly"))
        check_refetched(lambda entry: entry["windows"].update(rolling="not a window"))
        # The reset time is compared and hashed, so it has to be text.
        check_refetched(lambda entry: entry["windows"]["rolling"].update(resetsAt=123))
        check_refetched(lambda entry: entry["windows"]["weekly"].update(status=["ok"]))

    def test_rate_limited_error_keeps_what_was_fetched(self):
        env = self.synced()
        self.set_usage(a=(200, payload(100, 5, 5)), b=(200, payload(5, 5, 100)))
        rc, out, err = env.run("next", "1")
        self.assertEqual(rc, 1)
        self.assertIn("every account offering", err)
        rc, out, err = env.run("next", "1")
        self.assertEqual(rc, 1)
        self.assertEqual(sorted(CALLS), ["key-a", "key-b"], "the retry must not query the endpoint again")
        self.assertEqual(json.loads(env.state.read_text())["picked"], {})


if __name__ == "__main__":
    unittest.main()
