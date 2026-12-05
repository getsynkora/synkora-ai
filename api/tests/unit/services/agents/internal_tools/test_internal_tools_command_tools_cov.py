"""Additional coverage tests for command_tools security helpers and command parsing."""

from unittest.mock import patch

from src.services.agents.internal_tools import command_tools as cmd

MOD = "src.services.agents.internal_tools.command_tools"


class TestWorkspacePath:
    def test_delegates_to_workspace_manager(self):
        config = {"workspace_path": "/ws"}
        with patch(
            "src.services.agents.workspace_manager.get_workspace_path_from_config", return_value="/ws"
        ) as getter:
            assert cmd._get_workspace_path(config) == "/ws"
        getter.assert_called_once_with(config)


class TestShellMetacharacters:
    def test_command_separator_rejected(self):
        assert cmd._check_shell_metacharacters(["ls", "a; rm -rf /"]) is False

    def test_command_substitution_rejected(self):
        assert cmd._check_shell_metacharacters(["echo", "$(whoami)"]) is False

    def test_pipe_in_regex_allowed(self):
        assert cmd._check_shell_metacharacters(["grep", "foo\\|bar", "file.txt"]) is True


class TestValidatePath:
    def test_unresolvable_path_falls_back_to_abspath(self):
        with patch(f"{MOD}.os.path.realpath", side_effect=[OSError("loop"), "/ws"]):
            assert cmd._validate_path("/ws/new/file.txt", "/ws") is True

    def test_unresolvable_path_outside_workspace_rejected(self):
        with patch(f"{MOD}.os.path.realpath", side_effect=[OSError("loop"), "/ws"]):
            assert cmd._validate_path("/elsewhere/file.txt", "/ws") is False

    def test_unexpected_error_fails_closed(self):
        with patch(f"{MOD}.os.path.abspath", side_effect=ValueError("embedded null byte")):
            assert cmd._validate_path("bad\x00path", "/ws") is False


class TestValidateUrl:
    def test_subdomain_of_allowed_domain(self):
        assert cmd._validate_url("https://mirror.pypi.org/simple/") is True

    def test_lookalike_suffix_rejected(self):
        assert cmd._validate_url("https://evilpypi.org/simple/") is False

    def test_parse_error_fails_closed(self):
        with patch(f"{MOD}.urlparse", side_effect=ValueError("bad url")):
            assert cmd._validate_url("https://pypi.org") is False


class TestDangerousFlags:
    def test_combined_recursive_force_flag_rejected(self):
        assert cmd._validate_dangerous_flags("rm", ["rm", "-vfr", "dir"]) is False

    def test_single_flag_allowed(self):
        assert cmd._validate_dangerous_flags("rm", ["rm", "-v", "file"]) is True


class TestValidateFilePaths:
    def test_find_stops_at_first_predicate(self):
        with patch(f"{MOD}._validate_path", return_value=True) as validate:
            assert cmd._validate_file_paths("find", ["find", "/ws", "-name", "*.py"], "/ws") is True
        validate.assert_called_once_with("/ws", "/ws")

    def test_find_with_invalid_search_path(self):
        with patch(f"{MOD}._validate_path", return_value=False):
            assert cmd._validate_file_paths("find", ["find", "/etc", "-name", "*.conf"], "/ws") is False


class TestValidateGitCommands:
    def test_inline_config_rejected(self):
        assert cmd._validate_git_commands("git", "status", ["git", "-c", "core.fsmonitor=evil", "status"]) is False

    def test_upload_pack_rejected(self):
        assert cmd._validate_git_commands("git", "fetch", ["git", "fetch", "--upload-pack=evil"]) is False

    def test_clean_force_rejected(self):
        assert cmd._validate_git_commands("git", "clean", ["git", "clean", "-f"]) is False

    def test_force_push_rejected(self):
        assert cmd._validate_git_commands("git", "push", ["git", "push", "--force"]) is False

    def test_plain_status_allowed(self):
        assert cmd._validate_git_commands("git", "status", ["git", "status"]) is True


class TestIsCommandSafe:
    def test_empty_command(self):
        assert cmd._is_command_safe([]) is False

    def test_disallowed_git_subcommand(self):
        assert cmd._is_command_safe(["git", "definitely-not-a-subcommand"], None, skip_path_validation=True) is False

    def test_network_command_with_disallowed_url(self):
        with patch.dict(cmd.SAFE_COMMANDS, {"curl": []}):
            assert cmd._is_command_safe(["curl", "-s", "https://evil.example/x"], None, True) is False

    def test_network_command_with_allowed_url(self):
        with patch.dict(cmd.SAFE_COMMANDS, {"curl": []}):
            assert cmd._is_command_safe(["curl", "-s", "https://pypi.org/simple/"], None, True) is True


class TestRunCommandParsing:
    async def test_unbalanced_quotes_rejected(self):
        result = await cmd.internal_run_command("ls 'unterminated")
        assert result["success"] is False
        assert result["return_code"] == -1
        assert result["error"].startswith("Invalid command format:")

    async def test_malformed_array_rejected(self):
        result = await cmd.internal_run_command('["ls", ')
        assert result["success"] is False
        assert result["error"].startswith("Invalid command format:")
