#!/usr/bin/env python3
"""Pure tests for the runtime choice and the recovery prompt in deliver_ws.py."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("deliver_ws", ROOT / "scripts" / "deliver_ws.py")
assert SPEC and SPEC.loader
deliver_ws = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deliver_ws)

PROMPT = "Card c1234567890ab\nQuestion: Test?\nAnswer: Yes."


def _invalid_params():
    """A refused schema, which an older gateway answers without a numeric code."""
    from hermes_cli.gateway_client import GatewayRPCError

    error = GatewayRPCError("invalid_params")
    error.code = 4000
    return error


class RecoveryPromptTest(unittest.TestCase):
    def test_card_ids_are_read_from_the_dashboard_prompt(self):
        prompt = (
            "[mono-flow] The user has answered in the flow.\n"
            "1. Card c1234567890ab · atmos\n"
            "Question: What should be done?\n"
            "2. Card cabcdef123456 · Fortnox\n"
            "Question: Which receipts?\n"
        )
        self.assertEqual(
            deliver_ws.card_ids_from_prompt(prompt),
            ["c1234567890ab", "cabcdef123456"],
        )

    def test_recovery_prompt_keeps_the_answer_and_names_the_marker(self):
        recovery = deliver_ws.build_recovery_prompt(PROMPT, "default", "20260101_000000_abcdef")
        self.assertIn("Answer: Yes.", recovery)
        self.assertIn("20260101_000000_abcdef", recovery)
        self.assertIn("read-only", recovery)
        self.assertIn("RECOVERY_OK c1234567890ab", recovery)
        self.assertIn("the user's real answer", recovery)
        self.assertIn("Do not create a new mono-flow card", recovery)
        # No personal channel id or name is baked into the recovery prompt.
        self.assertNotRegex(recovery, r"\b\d{17,20}\b")
        self.assertNotIn("discord:", recovery)


class NotifyChannelTest(unittest.TestCase):
    """The notice channel is optional and configured by the operator."""

    def test_no_channel_means_no_notice_and_no_error(self):
        with mock.patch.object(deliver_ws, "NOTIFY_CHANNEL", ""), \
             mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(deliver_ws.subprocess, "run") as run:
            os.environ.pop("MONO_FLOW_NOTIFY_CHANNEL", None)
            deliver_ws._notify("mono-flow: test")
        run.assert_not_called()

    def test_configured_channel_receives_the_notice(self):
        with mock.patch.object(deliver_ws, "NOTIFY_CHANNEL", "chat:example"), \
             mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(deliver_ws.subprocess, "run") as run:
            os.environ.pop("MONO_FLOW_NOTIFY_CHANNEL", None)
            deliver_ws._notify("mono-flow: test")
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv[1:5], ["send", "--to", "chat:example", "mono-flow: test"])

    def test_environment_variable_overrides_the_default(self):
        with mock.patch.object(deliver_ws, "NOTIFY_CHANNEL", ""), \
             mock.patch.dict(os.environ, {"MONO_FLOW_NOTIFY_CHANNEL": "chat:from-env"}):
            self.assertEqual(deliver_ws._notify_channel(), "chat:from-env")


class DashboardRuntimeTest(unittest.TestCase):
    def test_port_is_read_from_both_ps_shapes(self):
        self.assertEqual(deliver_ws.port_from_command("hermes dashboard --port 9119"), 9119)
        self.assertEqual(
            deliver_ws.port_from_command(
                "python3 -c import sys ... dashboard', '--isolated', '--host', '127.0.0.1', '--port', '9119'"
            ),
            9119,
        )
        self.assertIsNone(
            deliver_ws.port_from_command("hermes gateway run --external-supervisor --port 9900")
        )
        self.assertIsNone(deliver_ws.port_from_command("hermes dashboard --host 127.0.0.1"))
        self.assertIsNone(deliver_ws.port_from_command("hermes dashboard --port 70000"))

    def test_a_dashboard_matches_only_its_own_profile(self):
        dashboard = "python3 hermes --profile default dashboard --isolated --host 127.0.0.1 --port 9119"
        self.assertTrue(deliver_ws._serves_profile(dashboard, "default"))
        self.assertFalse(deliver_ws._serves_profile(dashboard, "other"))
        self.assertTrue(
            deliver_ws._serves_profile("/home/user/.hermes/profiles/other/venv/bin/hermes dashboard --host 127.0.0.1", "other")
        )
        self.assertFalse(
            deliver_ws._serves_profile("/home/user/.hermes/profiles/default2/bin/hermes dashboard --host 127.0.0.1", "default")
        )

    def test_only_ui_sessions_get_the_dashboard(self):
        with mock.patch.object(deliver_ws, "session_source", return_value="desktop"), \
             mock.patch.object(deliver_ws, "dashboard_port_for_profile", return_value=9119):
            self.assertEqual(deliver_ws.ui_runtime("default", "s1"), (0, 9119))
        with mock.patch.object(deliver_ws, "session_source", return_value="kanban"), \
             mock.patch.object(deliver_ws, "dashboard_port_for_profile", return_value=9119):
            self.assertIsNone(deliver_ws.ui_runtime("default", "s1"))
        with mock.patch.object(deliver_ws, "session_source", return_value="desktop"), \
             mock.patch.object(deliver_ws, "dashboard_port_for_profile", return_value=None):
            self.assertIsNone(deliver_ws.ui_runtime("default", "s1"))

    def test_token_is_read_from_the_served_page(self):
        html = '<script>window.__HERMES_SESSION_TOKEN__="abc123";</script>'
        self.assertEqual(deliver_ws.TOKEN_RE.search(html).group(1), "abc123")
        self.assertIsNone(deliver_ws.TOKEN_RE.search("<html>withheld</html>"))


class SubmitSchemaTest(unittest.TestCase):
    """prompt.submit must work against both the current and the older schema."""

    def setUp(self):
        import sys
        import types

        self.errors = []

        class GatewayRPCBoom(ValueError):
            def __init__(self, reason, code=None, data=None):
                super().__init__(reason)
                self.code = code
                self.data = data or {}

        package = types.ModuleType("hermes_cli")
        module = types.ModuleType("hermes_cli.gateway_client")
        module.GatewayRPCError = GatewayRPCBoom
        self._saved = {
            name: sys.modules.get(name)
            for name in ("hermes_cli", "hermes_cli.gateway_client")
        }
        sys.modules["hermes_cli"] = package
        sys.modules["hermes_cli.gateway_client"] = module
        self.GatewayRPCError = GatewayRPCBoom

    def tearDown(self):
        import sys

        for name, saved in self._saved.items():
            if saved is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved

    def _client(self, failures):
        outer = self

        class Client:
            def __init__(self):
                self.calls = []

            async def rpc(self, method, **params):
                self.calls.append(params)
                if len(self.calls) <= failures:
                    raise outer.GatewayRPCError("invalid_params", 4000, {"reason": "invalid_params"})
                return {"status": "ok"}

        return Client()

    def test_current_schema_is_tried_first(self):
        client = self._client(failures=0)
        result = asyncio.run(deliver_ws._submit_prompt(client, "s1", "hello"))
        self.assertEqual(result["status"], "ok")
        self.assertNotIn("input_id", client.calls[0])

    def test_older_schema_gets_the_retry_with_input_id(self):
        client = self._client(failures=1)
        result = asyncio.run(deliver_ws._submit_prompt(client, "s1", "hello"))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(client.calls), 2)
        self.assertIn("input_id", client.calls[1])

    def test_other_refusals_are_not_retried(self):
        outer = self

        class Client:
            async def rpc(self, method, **params):
                raise outer.GatewayRPCError("SESSION_NOT_OWNED", 4090, {"reason": "SESSION_NOT_OWNED"})

        with self.assertRaises(self.GatewayRPCError):
            asyncio.run(deliver_ws._submit_prompt(Client(), "s1", "hej"))


class DeliveryRoutingTest(unittest.TestCase):
    """The answer must reach the chat's own runtime, and never quietly vanish."""

    def _deliver(self, *, runtime, token: str | None = "tok", dashboard=(0, "ok", ""),
                 gateway=(0, "ok", ""), allow_recovery: bool = False):
        calls = {"dashboard": 0, "gateway": 0, "recovery": 0}

        def fake_dashboard(*_a, **_kw):
            calls["dashboard"] += 1
            return dashboard

        def fake_gateway(*_a, **_kw):
            calls["gateway"] += 1
            return gateway

        def fake_recovery(*_a, **_kw):
            calls["recovery"] += 1
            return 0

        with mock.patch.object(deliver_ws, "ui_runtime", return_value=runtime), \
             mock.patch.object(deliver_ws, "dashboard_token", return_value=token), \
             mock.patch.object(deliver_ws, "_dashboard_delivery", side_effect=fake_dashboard), \
             mock.patch.object(deliver_ws, "_gateway_delivery", side_effect=fake_gateway), \
             mock.patch.object(deliver_ws, "_recover_or_fail", side_effect=fake_recovery), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = deliver_ws.deliver("default", "s1", PROMPT, allow_recovery=allow_recovery)
        return rc, calls

    def test_ui_session_is_delivered_to_the_dashboard_only(self):
        rc, calls = self._deliver(runtime=(0, 9119))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, {"dashboard": 1, "gateway": 0, "recovery": 0})

    def test_a_turn_owned_elsewhere_falls_back_to_that_owner(self):
        rc, calls = self._deliver(
            runtime=(0, 9119), dashboard=(1, "refused: SESSION_NOT_OWNED", "SESSION_NOT_OWNED")
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, {"dashboard": 1, "gateway": 1, "recovery": 0})

    def test_read_only_goes_to_recovery_without_touching_the_gateway(self):
        rc, calls = self._deliver(
            runtime=(0, 9119),
            dashboard=(1, "refused: session_read_only", "session_read_only"),
            allow_recovery=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, {"dashboard": 1, "gateway": 0, "recovery": 1})

    def test_read_only_without_consent_never_starts_a_billable_run(self):
        stderr = io.StringIO()
        with mock.patch.object(deliver_ws, "ui_runtime", return_value=(0, 9119)), \
             mock.patch.object(deliver_ws, "dashboard_token", return_value="tok"), \
             mock.patch.object(
                 deliver_ws, "_dashboard_delivery",
                 return_value=(1, "refused: session_read_only", "session_read_only"),
             ), \
             mock.patch.object(deliver_ws, "_recover") as recover, \
             redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            rc = deliver_ws.deliver("default", "s1", PROMPT)
        self.assertEqual(rc, deliver_ws.RECOVERY_NOT_CONSENTED)
        recover.assert_not_called()
        self.assertIn("recovery_not_consented", stderr.getvalue())

    def test_no_dashboard_uses_the_gateway(self):
        rc, calls = self._deliver(runtime=None)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, {"dashboard": 0, "gateway": 1, "recovery": 0})

    def test_unreachable_dashboard_falls_back_to_the_gateway(self):
        rc, calls = self._deliver(
            runtime=(0, 9119), dashboard=(1, "refused: dashboard transport", "dashboard_unreachable")
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, {"dashboard": 1, "gateway": 1, "recovery": 0})

    def test_missing_token_falls_back_to_the_gateway(self):
        rc, calls = self._deliver(runtime=(0, 9119), token=None)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, {"dashboard": 0, "gateway": 1, "recovery": 0})

    def test_terminal_refusals_recover_and_conflicts_do_not(self):
        self.assertTrue(deliver_ws._needs_recovery("refused: session_read_only data={}"))
        self.assertTrue(deliver_ws._needs_recovery("refused: session_not_found data={}"))
        self.assertFalse(deliver_ws._needs_recovery("refused: dashboard transport OSError: closed"))
        self.assertIn("SESSION_NOT_OWNED", deliver_ws.OWNED_ELSEWHERE)


class SubmitPromptQueueTest(unittest.TestCase):
    """An answer from the flow must queue behind a running turn, never hijack it."""

    def setUp(self):
        class GatewayRPCBoom(ValueError):
            def __init__(self, reason, code=None, data=None):
                super().__init__(reason)
                self.code = code
                self.data = data or {}

        package = types.ModuleType("hermes_cli")
        module = types.ModuleType("hermes_cli.gateway_client")
        module.GatewayRPCError = GatewayRPCBoom
        self.GatewayRPCError = GatewayRPCBoom
        self._saved = {
            name: sys.modules.get(name)
            for name in ("hermes_cli", "hermes_cli.gateway_client")
        }
        sys.modules["hermes_cli"] = package
        sys.modules["hermes_cli.gateway_client"] = module

    def tearDown(self):
        for name, saved in self._saved.items():
            if saved is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved

    class _Client:
        def __init__(self, failures=0):
            self.failures = failures
            self.calls = []

        async def rpc(self, method, **payload):
            self.calls.append((method, payload))
            if self.failures:
                self.failures -= 1
                raise _invalid_params()
            return {"status": "queued"}

    def _submit(self, client):
        return asyncio.run(deliver_ws._submit_prompt(client, "sid-1", PROMPT))

    def test_the_answer_is_submitted_as_queued(self):
        client = self._Client()
        receipt = self._submit(client)
        self.assertEqual(receipt, {"status": "queued"})
        method, payload = client.calls[0]
        self.assertEqual(method, "prompt.submit")
        self.assertIs(payload.get("queued"), True)
        self.assertEqual(payload["text"], PROMPT)
        self.assertNotIn("input_id", payload)

    def test_the_older_schema_keeps_the_queue_flag(self):
        client = self._Client(failures=1)
        self._submit(client)
        self.assertEqual(len(client.calls), 2)
        _method, payload = client.calls[1]
        self.assertTrue(payload.get("input_id"))
        self.assertIs(payload.get("queued"), True)

    def test_a_gateway_without_the_flag_still_gets_the_answer(self):
        client = self._Client(failures=2)
        self._submit(client)
        self.assertEqual(len(client.calls), 3)
        _method, payload = client.calls[2]
        self.assertTrue(payload.get("input_id"))
        self.assertNotIn("queued", payload)

    def test_an_unrelated_error_is_not_retried(self):
        from hermes_cli.gateway_client import GatewayRPCError

        class Boom(self._Client):
            async def rpc(self, method, **payload):
                self.calls.append((method, payload))
                raise GatewayRPCError("session_not_found")

        client = Boom()
        with self.assertRaises(GatewayRPCError):
            self._submit(client)
        self.assertEqual(len(client.calls), 1)


class UnknownOutcomeRoutingTest(unittest.TestCase):
    """A connection error after submit must never give a second attempt."""

    def _deliver(self, reason: str):
        with mock.patch.object(deliver_ws, "ui_runtime", return_value=(0, 9119)), mock.patch.object(
            deliver_ws, "dashboard_token", return_value="t" * 43
        ), mock.patch.object(
            deliver_ws,
            "_dashboard_delivery",
            return_value=(1, "refused: dashboard transport TimeoutError", reason),
        ), mock.patch.object(
            deliver_ws, "_gateway_delivery", return_value=(0, "admitted", "")
        ) as gateway, redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            rc = deliver_ws.deliver("default", "20260101_000000_abcdef", PROMPT)
        return rc, gateway

    def test_a_post_submit_failure_returns_unknown_and_stops(self):
        rc, gateway = self._deliver("delivery_unknown")
        self.assertEqual(rc, 3)
        gateway.assert_not_called()

    def test_a_pre_submit_failure_still_uses_the_gateway(self):
        rc, gateway = self._deliver("dashboard_unreachable")
        self.assertEqual(rc, 0)
        gateway.assert_called_once()

    def test_a_not_found_reason_counts_as_terminal(self):
        self.assertTrue(deliver_ws._needs_recovery("refused: session not found"))
        self.assertTrue(deliver_ws._needs_recovery("refused: unknown data={'reason': 'not_found'}"))
        self.assertFalse(deliver_ws._needs_recovery("refused: transport TimeoutError"))


class RecoveryChildEnvTest(unittest.TestCase):
    """The recovery child gets a profile-scoped environment, never the launcher's."""

    def _recover_env(self, profile: str, extra: dict[str, str]) -> dict[str, str]:
        captured: dict[str, str] = {}

        class Done:
            returncode = 0
            stdout = "RECOVERY_OK c1234567890ab"
            stderr = ""

        def fake_run(cmd, **kwargs):
            captured.update(kwargs.get("env") or {})
            captured["__cmd__"] = " ".join(str(part) for part in cmd)
            return Done()

        with mock.patch.object(deliver_ws.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict(os.environ, extra, clear=False):
            rc, _out = deliver_ws._recover(profile, "s1", PROMPT)
        self.assertEqual(rc, 0)
        return captured

    def test_two_profiles_get_their_own_home_and_no_inherited_secrets(self):
        extra = {
            "BWS_ACCESS_TOKEN": "bws-secret",
            "OPENAI_API_KEY": "sk-test-key",
            "HERMES_SESSION_ID": "session-launcher",
            "HERMES_HOME": "/tmp/launcher-home",
        }
        first = self._recover_env("alpha", extra)
        second = self._recover_env("beta", extra)
        for env in (first, second):
            for key in ("BWS_ACCESS_TOKEN", "OPENAI_API_KEY", "HERMES_SESSION_ID"):
                self.assertNotIn(key, env)
            self.assertEqual(env["HERMES_QUIET"], "1")
        self.assertNotEqual(first["HERMES_HOME"], second["HERMES_HOME"])
        self.assertTrue(first["HERMES_HOME"].endswith("/alpha"))
        self.assertTrue(second["HERMES_HOME"].endswith("/beta"))
        self.assertEqual(first["HERMES_PROFILE"], "alpha")
        self.assertEqual(second["HERMES_PROFILE"], "beta")
        self.assertIn("-p alpha", first["__cmd__"])
        self.assertIn("-p beta", second["__cmd__"])

    def test_recovery_requires_explicit_consent(self):
        with mock.patch.object(deliver_ws, "_recover") as recover, \
             redirect_stderr(io.StringIO()) as stderr:
            rc = deliver_ws._recover_or_fail("default", "s1", PROMPT, "session_read_only")
        self.assertEqual(rc, deliver_ws.RECOVERY_NOT_CONSENTED)
        recover.assert_not_called()
        self.assertIn("recovery_not_consented", stderr.getvalue())
        with mock.patch.object(deliver_ws, "_recover", return_value=(0, "RECOVERY_OK")) as recover, \
             mock.patch.object(deliver_ws, "_notify") as notify, \
             redirect_stdout(io.StringIO()):
            rc = deliver_ws._recover_or_fail(
                "default", "s1", PROMPT, "session_read_only", allow_recovery=True
            )
        self.assertEqual(rc, 0)
        recover.assert_called_once()
        notify.assert_called_once()


class NotifyChildEnvTest(unittest.TestCase):
    def test_notify_nothing_is_sent_when_no_channel(self):
        with mock.patch.object(deliver_ws, "NOTIFY_CHANNEL", ""), \
             mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(deliver_ws.subprocess, "run") as run:
            os.environ.pop("MONO_FLOW_NOTIFY_CHANNEL", None)
            deliver_ws._notify("mono-flow: test", "default")
        run.assert_not_called()


class DefaultProfileHomeTest(unittest.TestCase):
    """The default profile's home is the Hermes root, not profiles/default."""

    def test_profile_home_uses_the_core_resolver(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "MONO_FLOW_ROOT": tmp,
                "HERMES_HOME": "",
                "HERMES_SESSION_PROFILE": "",
                "HERMES_PROFILE": "",
            }
            saved = {key: os.environ.get(key) for key in env}
            try:
                for key, value in env.items():
                    if value:
                        os.environ[key] = value
                    else:
                        os.environ.pop(key, None)
                self.assertEqual(deliver_ws.profile_home("default"), Path(tmp))
                self.assertEqual(
                    deliver_ws.profile_home("agent"), Path(tmp) / "profiles" / "agent"
                )
                self.assertEqual(
                    deliver_ws.profile_home("default"), deliver_ws.core.profile_home("default")
                )
                self.assertEqual(
                    deliver_ws.profile_home("agent"), deliver_ws.core.profile_home("agent")
                )
                env_default = deliver_ws.core.child_env("default")
                self.assertEqual(env_default["HERMES_HOME"], str(Path(tmp)))
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def test_session_source_reads_the_default_profile_root_ledger(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)")
            conn.execute("INSERT INTO sessions(id, source) VALUES('s1', 'desktop')")
            conn.commit()
            conn.close()
            saved = {key: os.environ.get(key) for key in ("MONO_FLOW_ROOT", "HERMES_HOME")}
            try:
                os.environ["MONO_FLOW_ROOT"] = tmp
                os.environ.pop("HERMES_HOME", None)
                self.assertEqual(deliver_ws.session_source("default", "s1"), "desktop")
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
