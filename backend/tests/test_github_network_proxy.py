import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app.services import github_network as network


class GitHubProxyTests(unittest.TestCase):
    def test_proxy_only_applies_to_github(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("USAGE_TEST_TMP", ".")) as directory:
            config = Path(directory) / "proxy.json"
            config.write_text(json.dumps({"enabled":True,"proxy":"socks5h://host.docker.internal:7897"}),encoding="utf-8")
            with patch.object(network,"CONFIG_PATH",config),patch.dict(os.environ,{"NO_PROXY":"*","HTTPS_PROXY":""}):
                env=network.github_git_environment("https://oauth2:private@github.com/owner/repo")
                self.assertEqual(env["HTTPS_PROXY"],"socks5h://host.docker.internal:7897")
                self.assertEqual(env["NO_PROXY"],"")
                self.assertEqual(os.environ["NO_PROXY"],"*")
                self.assertEqual(os.environ["HTTPS_PROXY"],"")
                self.assertEqual(network.github_http_options("https://api.github.com/repos/x/y")["trust_env"],False)
                self.assertIsNone(network.github_git_environment("https://git.example.com/o/r"))
                self.assertEqual(network.github_http_options("https://models.example.org/v1"),{})
                self.assertIsNone(network.github_proxy("https://github.com.example.com/repo"))
                config.write_text('{"enabled":false}',encoding="utf-8")
                self.assertIsNone(network.github_git_environment("https://github.com/x/y"))

    def test_absent_configuration_preserves_original_network(self):
        with patch.object(network,"CONFIG_PATH",Path("missing-proxy-config.json")):
            self.assertIsNone(network.github_git_environment("https://github.com/x/y"))
            self.assertEqual(network.github_http_options("https://api.github.com"),{})
