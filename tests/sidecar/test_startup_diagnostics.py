"""Safe startup diagnostics do not disclose exception payloads."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import unittest
from unittest.mock import patch

from mempalace_tasks import cli, discovery, launcher, stdio_frontend
from portable_lifecycle_fixture import ConfigurationFixture, IdentityServer, ROOT_TOKEN


class StartupDiagnosticsTests(unittest.TestCase):
    def test_owner_timeout_reports_probe_phase_and_reason_without_starting_child(self):
        fixture = ConfigurationFixture()
        self.addCleanup(fixture.close)
        server = IdentityServer(fixture.config, identity_delay=1)
        self.addCleanup(server.close)
        server.publish()
        with self.assertRaises(discovery.DiscoveryError) as caught:
            launcher.start(fixture.path, timeout=0.25)
        self.assertEqual(caught.exception.code, "owner_unready")
        self.assertEqual(getattr(caught.exception, "phase", None), "wait_owner")
        self.assertEqual(getattr(caught.exception, "reason", None), "timeout")
        self.assertFalse(list(fixture.config.runtime_dir.glob("launch-*.log")))

    def test_cli_prints_only_allowlisted_startup_diagnostic_fields(self):
        for phase, reason, expected in (
                ("wait_owner", "timeout", "phase=wait_owner reason=timeout"),
                (ROOT_TOKEN, "timeout", None),
                ("wait_owner", ROOT_TOKEN, None)):
            with self.subTest(phase=phase, reason=reason):
                error = discovery.DiscoveryError("owner_unready", ROOT_TOKEN)
                error.phase, error.reason = phase, reason
                output, errors = StringIO(), StringIO()
                with patch.object(stdio_frontend, "main", side_effect=error), \
                        redirect_stdout(output), redirect_stderr(errors):
                    code = cli.main(["mcp"])
                self.assertEqual(code, 1)
                self.assertEqual(output.getvalue(), "")
                self.assertNotIn(ROOT_TOKEN, errors.getvalue())
                if expected is not None:
                    self.assertIn(expected, errors.getvalue())
                else:
                    self.assertNotIn("phase=", errors.getvalue())
