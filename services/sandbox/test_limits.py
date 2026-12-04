"""Resource-limit and per-tenant-cap tests (mocks only; no bwrap or Linux needed).

Run with: python -m pytest services/sandbox/test_limits.py   (or python -m unittest test_limits)
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

HERE = Path(__file__).resolve().parent
_WORKSPACES = tempfile.mkdtemp(prefix="sandbox-test-ws-")


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_app():
    os.environ["SANDBOX_API_KEY"] = "synthetic-service-secret-for-tests-only-123"
    os.environ["WORKSPACES_BASE"] = _WORKSPACES
    sys.path.insert(0, str(HERE))
    try:
        return _load("sandbox_app_limits_test", "app.py")
    finally:
        sys.path.remove(str(HERE))


class TestIsolationArgs(unittest.TestCase):
    def setUp(self):
        self.isolation = _load("sandbox_isolation_limits_test", "isolation.py")
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [
            patch.object(self.isolation.shutil, "which", lambda name, path=None: f"/usr/bin/{name}"),
            patch.object(self.isolation, "runtime_config", lambda: self.tmp),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def _args(self, features):
        with patch.object(self.isolation, "bwrap_features", lambda binary: frozenset(features)):
            return self.isolation.isolated_command(self.tmp, self.tmp, ["make", "test"], {})

    def test_sized_tmpfs_userns_lock_and_nproc_when_supported(self):
        args = self._args({"--size", "--disable-userns"})
        size_at = args.index("--size")
        self.assertEqual(args[size_at + 1], str(self.isolation.TMPFS_SIZE_MB * 1024 * 1024))
        self.assertEqual(args[size_at + 2 : size_at + 4], ["--tmpfs", "/tmp"])
        self.assertIn("--disable-userns", args)
        self.assertLess(args.index("--unshare-user"), args.index("--disable-userns"))
        limit = self.isolation.RLIMIT_NPROC
        self.assertEqual(args[-5:], ["/usr/bin/prlimit", f"--nproc={limit}:{limit}", "--", "make", "test"])

    def test_unsupported_options_are_left_out(self):
        args = self._args(set())
        self.assertNotIn("--size", args)
        self.assertNotIn("--disable-userns", args)
        self.assertIn("--tmpfs", args)

    def test_defaults_are_generous_but_finite(self):
        iso = self.isolation
        self.assertEqual(
            (iso.RLIMIT_NPROC, iso.RLIMIT_AS_MB, iso.RLIMIT_FSIZE_MB, iso.RLIMIT_NOFILE, iso.RLIMIT_CPU_SECONDS),
            (1024, 4096, 2048, 4096, 7200),
        )
        self.assertEqual(iso.TMPFS_SIZE_MB, 1024)

    def test_feature_probe_requires_working_disable_userns(self):
        iso = self.isolation

        def run(argv, **kwargs):
            if argv[1] == "--help":
                return SimpleNamespace(stdout="  --size BYTES\n  --disable-userns\n", stderr="", returncode=0)
            return SimpleNamespace(stdout=b"", stderr=b"", returncode=self.probe_rc)

        with patch.object(iso.subprocess, "run", side_effect=run):
            self.probe_rc = 1
            iso.bwrap_features.cache_clear()
            self.assertEqual(iso.bwrap_features("/usr/bin/bwrap"), frozenset({"--size"}))
            self.probe_rc = 0
            iso.bwrap_features.cache_clear()
            self.assertEqual(iso.bwrap_features("/usr/bin/bwrap"), frozenset({"--size", "--disable-userns"}))
        with patch.object(iso.subprocess, "run", side_effect=OSError("no bwrap")):
            iso.bwrap_features.cache_clear()
            self.assertEqual(iso.bwrap_features("/usr/bin/bwrap"), frozenset())

    def test_rlimits_applied_in_preexec(self):
        iso = self.isolation
        calls = {}
        with (
            patch.object(iso.resource, "setrlimit", lambda limit, value: calls.__setitem__(limit, value)),
            patch.object(iso.resource, "getrlimit", lambda limit: (iso.resource.RLIM_INFINITY,) * 2),
        ):
            iso.apply_rlimits()
        mib = 1024 * 1024
        self.assertEqual(calls[iso.resource.RLIMIT_AS], (4096 * mib, 4096 * mib))
        self.assertEqual(calls[iso.resource.RLIMIT_FSIZE], (2048 * mib, 2048 * mib))
        self.assertEqual(calls[iso.resource.RLIMIT_NOFILE], (4096, 4096))
        self.assertEqual(calls[iso.resource.RLIMIT_CPU], (7200, 7200))
        self.assertEqual(calls[iso.resource.RLIMIT_CORE], (0, 0))
        # NPROC on the launcher would count every process of the service UID; it is set inside via prlimit.
        self.assertNotIn(iso.resource.RLIMIT_NPROC, calls)

    def test_rlimits_never_exceed_an_existing_hard_limit(self):
        iso = self.isolation
        calls = {}
        with (
            patch.object(iso.resource, "setrlimit", lambda limit, value: calls.__setitem__(limit, value)),
            patch.object(iso.resource, "getrlimit", lambda limit: (256, 256)),
        ):
            iso.apply_rlimits()
        self.assertEqual(calls[iso.resource.RLIMIT_NOFILE], (256, 256))


class TestExecCaps(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _load_app()

    def setUp(self):
        self.app._tenant_exec_counts.clear()

    def _request(self, tenant="tenant-a"):
        return self.app.ExecRequest(tenant_id=tenant, agent_id="agent", command=["true"], timeout=5)

    def _key(self, tenant="tenant-a"):
        return self.app.issue_capability(self.app.SANDBOX_API_KEY, tenant, "agent")

    def _fake_process(self):
        proc = MagicMock()
        proc.stdout.read = AsyncMock(side_effect=[b"ok", b""])
        proc.wait = AsyncMock(return_value=0)
        proc.returncode = 0
        proc.pid = 1
        return proc

    async def test_one_tenant_cannot_hold_every_exec_slot(self):
        app = self.app
        self.assertLess(app.MAX_CONCURRENT_EXEC_PER_TENANT, app.MAX_CONCURRENT_EXEC)
        app._tenant_exec_counts["tenant-a"] = app.MAX_CONCURRENT_EXEC_PER_TENANT
        spawn = AsyncMock(return_value=self._fake_process())
        with (
            patch.object(app, "isolated_command", lambda *a, **k: ["true"]),
            patch.object(app.asyncio, "create_subprocess_exec", spawn),
        ):
            with self.assertRaises(app.HTTPException) as ctx:
                await app.exec_command(self._request("tenant-a"), self._key("tenant-a"))
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertEqual(ctx.exception.detail, "Tenant execution limit reached")
            spawn.assert_not_called()
            # The refused request must not leak or steal a slot.
            self.assertEqual(app._tenant_exec_counts["tenant-a"], app.MAX_CONCURRENT_EXEC_PER_TENANT)

            result = await app.exec_command(self._request("tenant-b"), self._key("tenant-b"))
        self.assertTrue(result["success"], result)
        self.assertNotIn("tenant-b", app._tenant_exec_counts)
        self.assertIs(spawn.call_args.kwargs["preexec_fn"], app.apply_rlimits)

    async def test_slot_is_released_when_execution_fails(self):
        app = self.app
        with (
            patch.object(app, "isolated_command", lambda *a, **k: ["true"]),
            patch.object(app.asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("boom"))),
        ):
            result = await app.exec_command(self._request(), self._key())
        self.assertFalse(result["success"])
        self.assertEqual(app._tenant_exec_counts, {})

    async def test_file_api_refuses_git_metadata(self):
        app = self.app
        key = self._key()
        workspace = app._workspace("tenant-a", "agent")
        (workspace / "repo" / ".git").mkdir(parents=True, exist_ok=True)
        (workspace / "repo" / "alias").symlink_to(workspace / "repo" / ".git")
        for path in ("repo/.git/config", "repo/.git/hooks/pre-commit", "repo/alias/config"):
            result = await app.write_file(
                app.FileWriteRequest(tenant_id="tenant-a", agent_id="agent", path=path, content="[core]"), key
            )
            self.assertFalse(result["success"], path)
            with self.assertRaises(app.HTTPException):
                await app.write_binary(
                    app.BinaryWriteRequest(tenant_id="tenant-a", agent_id="agent", path=path, content_base64="eA=="),
                    key,
                )
        with self.assertRaises(app.HTTPException):
            await app.create_dir(app.DirRequest(tenant_id="tenant-a", agent_id="agent", path="repo/.git/hooks"), key)
        self.assertFalse((workspace / "repo" / ".git" / "config").exists())
        ok = await app.write_file(
            app.FileWriteRequest(tenant_id="tenant-a", agent_id="agent", path="repo/.gitignore", content="x"), key
        )
        self.assertTrue(ok["success"])


if __name__ == "__main__":
    unittest.main()
