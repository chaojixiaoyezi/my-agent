"""不带包路径时，只检查 CLI 给不同安装来源的下一步指引。"""
import io
import unittest
from argparse import ArgumentParser
from contextlib import redirect_stdout
from unittest.mock import patch

from agent_py_agent.cli import update


class PackageUpdateGuidance(unittest.TestCase):
    def guidance(self, kind, *options):
        parser = ArgumentParser()
        update.add_update_subcommand(parser.add_subparsers())
        args = parser.parse_args(["update", *options])
        output = io.StringIO()
        with patch.object(update, "detect_install_source", return_value=update.InstallSource(kind, None)):
            with redirect_stdout(output):
                self.assertEqual(args.func(args), 1)
        return output.getvalue()

    def test_offline_update_without_package_points_to_the_installed_cli(self):
        for options in (["--check"], []):
            with self.subTest(options=options):
                message = self.guidance("offline", *options)
                self.assertIn("bin/my-agent-preview update --package", message)
                self.assertIn(".run", message)
                self.assertIn("--check", message)
                self.assertNotIn("pip", message)

    def test_pip_install_keeps_its_own_guidance(self):
        self.assertIn("pip install", self.guidance("pip", "--check"))
