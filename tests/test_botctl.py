import importlib.util
import pathlib
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("botctl", ROOT / "BOTS" / "botctl.py")
botctl = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(botctl)


class BotCtlHelpersTest(unittest.TestCase):
    def test_bot_prefixes_are_recognized(self):
        for unit in ("bot-mail.service", "bot_mail.service", "bot.backup.service"):
            self.assertTrue(botctl.is_bot_unit(unit), unit)
        for unit in ("ssh.service", "mybot-mail.service", "bot-mail.socket"):
            self.assertFalse(botctl.is_bot_unit(unit), unit)

    def test_enabled_state_includes_runtime_and_linked_units(self):
        for state in ("enabled", "enabled-runtime", "linked", "linked-runtime"):
            self.assertTrue(botctl.is_enabled_state(state), state)
        for state in ("disabled", "static", "indirect", "masked", "unknown"):
            self.assertFalse(botctl.is_enabled_state(state), state)

    def test_short_name_removes_only_known_prefix(self):
        self.assertEqual(botctl.short_name("bot-mail.service"), "mail")
        self.assertEqual(botctl.short_name("bot_mail.service"), "mail")
        self.assertEqual(botctl.short_name("bot.backup.service"), "backup")

    def test_filter_searches_name_unit_description_and_state(self):
        rows = [
            {"name": "mail", "unit": "bot-mail.service", "desc": "Telegram relay",
             "active": "active", "enabled": "enabled"},
            {"name": "backup", "unit": "bot.backup.service", "desc": "Nightly archive",
             "active": "failed", "enabled": "disabled"},
        ]
        self.assertEqual(len(botctl.filter_rows(rows, "TELEGRAM")), 1)
        self.assertEqual(botctl.filter_rows(rows, "failed")[0]["name"], "backup")
        self.assertEqual(botctl.filter_rows(rows, "bot.backup"), [rows[1]])
        self.assertEqual(botctl.filter_rows(rows, ""), rows)

    def test_filter_searches_service_aliases(self):
        rows = [
            {"name": "mail", "unit": "bot-mail.service", "desc": "Telegram relay",
             "active": "active", "enabled": "enabled", "aliases": ["почта", "mailer"]},
        ]
        self.assertEqual(botctl.filter_rows(rows, "ПОЧТА"), rows)

    def test_alias_parser_deduplicates_and_rejects_control_chars(self):
        self.assertEqual(botctl.parse_aliases("mailer, Почта, mailer"), ["mailer", "Почта"])
        with self.assertRaises(ValueError):
            botctl.parse_aliases("valid, bad\nname")
        with self.assertRaises(ValueError):
            botctl.parse_aliases("x" * 41)

    def test_aliases_are_saved_atomically_in_separate_metadata_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(botctl, "NOTES_DIR", tmp):
                with patch.object(botctl, "ALIASES_FILE", str(pathlib.Path(tmp) / "aliases.json")):
                    botctl.write_aliases("bot-mail.service", ["mailer", "почта"])
                    self.assertEqual(botctl.read_aliases("bot-mail.service"), ["mailer", "почта"])
                    botctl.write_aliases("bot-mail.service", [])
                    self.assertEqual(botctl.read_aliases("bot-mail.service"), [])

    def test_live_selector_filters_by_substring_case_insensitively(self):
        items = ["ssh.service", "cron.service", "seabattle.service", "bot-mail.service"]
        self.assertEqual(
            botctl.filter_list_items(items, "BATTLE"),
            [(2, "seabattle.service")],
        )
        self.assertEqual(
            botctl.filter_list_items(items, "service"),
            list(enumerate(items)),
        )
        self.assertEqual(botctl.filter_list_items(items, ""), list(enumerate(items)))

    def test_systemd_execstart_argument_escaping(self):
        self.assertEqual(
            botctl.systemd_quote_arg("/opt/my bot/$name%script.py"),
            '"/opt/my bot/$$name%%script.py"',
        )
        self.assertEqual(botctl.systemd_quote_arg('/opt/a"b'), '"/opt/a\\"b"')

    def test_recent_log_lines_returns_only_requested_tail(self):
        class Result:
            returncode = 0
            stderr = ""
            stdout = "\n".join(f"line-{i}" for i in range(12))

        with patch.object(botctl.subprocess, "run", return_value=Result()) as mocked:
            self.assertEqual(botctl.recent_log_lines("bot-mail.service", 5),
                             [f"line-{i}" for i in range(7, 12)])
            self.assertIn("journalctl", mocked.call_args.args[0])

    def test_recent_log_lines_reports_journal_errors(self):
        class Result:
            returncode = 1
            stderr = "No journal files"
            stdout = ""

        with patch.object(botctl.subprocess, "run", return_value=Result()):
            self.assertEqual(botctl.recent_log_lines("bot-mail.service", 8),
                             ["Журнал недоступен: No journal files"])

    def test_script_runner_is_detected_from_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = pathlib.Path(tmp) / "worker.py"
            script.write_text("print('ok')", encoding="utf-8")
            with patch.object(botctl.shutil, "which", return_value="/usr/bin/python3"):
                self.assertEqual(botctl.detect_script_command(str(script)),
                                 ("/usr/bin/python3", []))

    def test_script_runner_is_detected_from_env_shebang(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = pathlib.Path(tmp) / "worker"
            script.write_text("#!/usr/bin/env -S node --trace-warnings\\n", encoding="utf-8")
            with patch.object(botctl.shutil, "which", return_value="/usr/bin/node"):
                self.assertEqual(botctl.detect_script_command(str(script)),
                                 ("/usr/bin/node", ["--trace-warnings"]))

    def test_unknown_non_executable_script_has_no_guessed_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = pathlib.Path(tmp) / "worker.data"
            script.write_text("data", encoding="utf-8")
            self.assertIsNone(botctl.detect_script_command(str(script)))

    def test_legacy_note_path_is_preserved(self):
        with patch.object(botctl, "NOTES_DIR", "/tmp/botctl-test-notes"):
            self.assertEqual(botctl.note_path("bot-mail.service"), "/tmp/botctl-test-notes/mail.md")
            self.assertEqual(botctl.note_path("bot_mail.service"), "/tmp/botctl-test-notes/bot_mail.md")
            self.assertEqual(botctl.note_path("bot.mail.service"), "/tmp/botctl-test-notes/bot.mail.md")


    def test_directory_listing_hides_dotfiles_and_sorts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "z-folder").mkdir()
            (root / "A-folder").mkdir()
            (root / "b.txt").write_text("b")
            (root / ".hidden").write_text("hidden")
            dirs, files = botctl.list_directory_entries(tmp)
            self.assertEqual(dirs, ["A-folder", "z-folder"])
            self.assertEqual(files, ["b.txt"])
            dirs, files = botctl.list_directory_entries(tmp, show_hidden=True)
            self.assertEqual(files, [".hidden", "b.txt"])

    def test_directory_listing_can_return_only_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "folder").mkdir()
            (root / "file.txt").write_text("data")
            dirs, files = botctl.list_directory_entries(tmp, directories_only=True)
            self.assertEqual(dirs, ["folder"])
            self.assertEqual(files, [])



if __name__ == "__main__":
    unittest.main()
