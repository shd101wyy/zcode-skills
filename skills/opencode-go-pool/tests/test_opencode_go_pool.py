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
                meter = body["usage"]["monthly"]
                if meter["resetsAt"] == DEFAULT_RESET and not same_account:
                    meter["resetsAt"] = RESETS[key]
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
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["slotOf"], {"opencode-go-a": 1, "opencode-go-b": 2})
        self.assertEqual(state["models"][DS]["thoughtLevel"], "high")
        self.assertEqual(state["models"][DS]["cursor"], 1)
        self.assertIsNone(state["models"][MUSE]["thoughtLevel"])
        self.assertIn("removed stale: oc-go-1, oc-go-2", out)
        self.assertEqual((env.agents / "deepseek-flash.md").read_text(), "hand-made\n")
        muse = (env.agents / (M1 + ".md")).read_text()
        self.assertIn(f"model: opencode-go-a/{MUSE}", muse)
        self.assertNotIn("thoughtLevel", muse)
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
            f"model {DS}  thought level: model default  pool: 2",
            f"* {P1}: opencode-go-a (A)",
            f"  {P2}: opencode-go-b (B)",
            f"model {MUSE}  thought level: model default  pool: 2",
            f"* {M1}: opencode-go-a (A)",
            f"  {M2}: opencode-go-b (B)",
        ])


class ThoughtLevelTests(PoolTestCase):
    def migrated(self):
        files = {"oc-go-1.md": MANAGED, "oc-go-2.md": MANAGED}
        return self.synced(state=LEGACY_STATE, files=files)

    def test_is_set_for_one_model_only(self):
        env = self.migrated()
        rc, out, err = env.run("sync", "--model", MUSE, "--thought-level", "high")
        self.assertEqual(rc, 0, err)
        self.assertIn("thoughtLevel: high", (env.agents / (M1 + ".md")).read_text())
        self.assertIn("unchanged: deepseek-v4.1-flash", out)

    def test_none_clears_it_and_plain_sync_remembers(self):
        env = self.migrated()
        env.run("sync", "--model", MUSE, "--thought-level", "high")
        env.run("sync", "--model", MUSE, "--thought-level", "none")
        env.run("sync")
        self.assertNotIn("thoughtLevel", (env.agents / (M1 + ".md")).read_text())
        self.assertIn("thoughtLevel: high", (env.agents / (P1 + ".md")).read_text())

    def test_needs_a_model(self):
        env = self.migrated()
        self.assertRefused(env, "pass --model", "sync", "--thought-level", "high")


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
        # 3% left is under the default reserve of 5, so the unknown account goes first...
        self.assertEqual(self.next(env, "2")[0], [P2, P1])
        # ...and healthy enough with a lower reserve.
        env = self.synced()
        self.set_usage(a=(200, payload(97, 31, 29)), b=(401, "HTTP 401: Unauthorized"))
        self.assertEqual(self.next(env, "2", "--reserve", "2")[0], [P1, P2])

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

    def test_equal_usage_alternates(self):
        env = self.synced()
        self.set_usage(a=(200, payload(10, 10, 10)), b=(200, payload(10, 10, 10)))
        seq = self.next(env, "1")[0] + self.next(env, "1")[0] + self.next(env, "1")[0]
        self.assertEqual(seq, [P1, P2, P1])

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
        env = self.env([("opencode-go-a", "A", ["Vendor/Model:X"], ["Vendor/Model:X"], [], "k")])
        rc, out, err = env.run("sync")
        self.assertEqual(rc, 0, err)
        self.assertEqual(env.profiles(), ["oc-go-vendor-model-x-1.md"])

    def test_provider_without_an_enabled_model_and_other_providers_are_ignored(self):
        other = ("other-provider", "Other", [DS], [DS], [], "k", "other-template")
        env = self.synced([other, ("opencode-go-a", "A", [], [], [], "k")])
        self.assertEqual(env.profiles(), [])


if __name__ == "__main__":
    unittest.main()
