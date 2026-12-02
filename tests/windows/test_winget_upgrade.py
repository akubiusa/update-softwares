import os
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from src.windows.winget_outdated import WingetPinListError
from src.windows.winget_upgrade import (
  DRY_RUN_ENV,
  load_allowlist,
  post_upgrade_comment,
  run_winget_upgrade,
  select_targets,
  upgrade_package,
)

MODULE = "src.windows.winget_upgrade"


def _pkg(package_id, auto_updatable=True):
  return {
    "Id": package_id,
    "Name": f"name-{package_id}",
    "Installed": "1.0",
    "Latest": "2.0",
    "AutoUpdatable": auto_updatable,
  }


def _completed(returncode=0):
  return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr="")


class TestLoadAllowlist(unittest.TestCase):
  def _load(self, content, encoding="utf-8"):
    with tempfile.TemporaryDirectory() as d:
      path = os.path.join(d, "winget_auto_update.txt")
      with open(path, "wb") as f:
        f.write(content.encode(encoding))
      return load_allowlist(path)

  def test_ignores_comments_and_blank_lines(self):
    content = "# comment\n\nCubeSoft.CubePDF\n   \n  # indented comment\nVendor.Other\n"
    self.assertEqual(self._load(content), {"cubesoft.cubepdf", "vendor.other"})

  def test_trims_whitespace_and_collapses_duplicates_case_insensitively(self):
    content = "  CubeSoft.CubePDF  \ncubesoft.cubepdf\nCUBESOFT.CUBEPDF\r\n"
    self.assertEqual(self._load(content), {"cubesoft.cubepdf"})

  def test_tolerates_utf8_bom(self):
    self.assertEqual(self._load("CubeSoft.CubePDF\n", encoding="utf-8-sig"), {"cubesoft.cubepdf"})

  def test_separate_packages_are_separate_entries(self):
    self.assertEqual(
      self._load("CubeSoft.CubePDF\nCubeSoft.CubePDFUtility\n"),
      {"cubesoft.cubepdf", "cubesoft.cubepdfutility"},
    )

  def test_missing_file_means_no_targets(self):
    with tempfile.TemporaryDirectory() as d:
      self.assertEqual(load_allowlist(os.path.join(d, "missing.txt")), set())

  def test_empty_file_means_no_targets(self):
    self.assertEqual(self._load(""), set())

  def test_unreadable_file_means_no_targets(self):
    with patch("builtins.open", side_effect=PermissionError("denied")):
      self.assertEqual(load_allowlist("data/winget_auto_update.txt"), set())

  def test_undecodable_file_means_no_targets(self):
    with tempfile.TemporaryDirectory() as d:
      path = os.path.join(d, "winget_auto_update.txt")
      with open(path, "wb") as f:
        f.write(b"\xff\xfe\xfa")
      self.assertEqual(load_allowlist(path), set())


class TestSelectTargets(unittest.TestCase):
  def test_targets_are_the_intersection_of_auto_updatable_and_allowlisted(self):
    outdated = [_pkg("Vendor.A"), _pkg("Vendor.B"), _pkg("Vendor.C")]
    targets, skipped = select_targets(outdated, set(), {"vendor.a", "vendor.c"})
    self.assertEqual([p["Id"] for p in targets], ["Vendor.A", "Vendor.C"])
    self.assertEqual(skipped, [])

  def test_pinned_allowlisted_package_is_skipped_even_when_auto_updatable(self):
    outdated = [_pkg("Vendor.A"), _pkg("Vendor.Pin")]
    targets, skipped = select_targets(outdated, {"Vendor.Pin"}, {"vendor.a", "vendor.pin"})
    self.assertEqual([p["Id"] for p in targets], ["Vendor.A"])
    self.assertEqual([(p["Id"], reason) for p, reason in skipped], [("Vendor.Pin", "pinned")])

  def test_manual_allowlisted_package_is_skipped(self):
    outdated = [_pkg("Vendor.Manual", auto_updatable=False)]
    targets, skipped = select_targets(outdated, set(), {"vendor.manual"})
    self.assertEqual(targets, [])
    self.assertEqual([(p["Id"], reason) for p, reason in skipped], [("Vendor.Manual", "manual update required")])

  def test_matching_is_case_insensitive(self):
    targets, _ = select_targets([_pkg("CubeSoft.CubePDF")], set(), {"cubesoft.cubepdf"})
    self.assertEqual([p["Id"] for p in targets], ["CubeSoft.CubePDF"])

  def test_package_with_similar_id_is_not_selected(self):
    targets, skipped = select_targets([_pkg("CubeSoft.CubePDFUtility")], set(), {"cubesoft.cubepdf"})
    self.assertEqual((targets, skipped), ([], []))

  def test_skipped_follows_outdated_order(self):
    outdated = [_pkg("Vendor.M", auto_updatable=False), _pkg("Vendor.P")]
    _, skipped = select_targets(outdated, {"Vendor.P"}, {"vendor.m", "vendor.p"})
    self.assertEqual([p["Id"] for p, _ in skipped], ["Vendor.M", "Vendor.P"])


class TestUpgradePackage(unittest.TestCase):
  EXPECTED_ARGS = [
    "winget", "upgrade", "--id", "CubeSoft.CubePDF", "-e", "--source", "winget",
    "--silent", "--accept-source-agreements", "--accept-package-agreements", "--disable-interactivity",
  ]

  @patch(f"{MODULE}.subprocess.run")
  def test_runs_exact_command_without_waiting_for_input(self, mock_run):
    mock_run.return_value = _completed(0)
    self.assertTrue(upgrade_package("CubeSoft.CubePDF"))
    args = mock_run.call_args[0][0]
    self.assertEqual(args, self.EXPECTED_ARGS)
    self.assertNotIn("--all", args)
    self.assertEqual(mock_run.call_args[1]["stdin"], subprocess.DEVNULL)
    self.assertEqual(mock_run.call_args[1]["timeout"], 600)

  @patch(f"{MODULE}.subprocess.run")
  def test_nonzero_exit_is_failure(self, mock_run):
    mock_run.return_value = _completed(1)
    self.assertFalse(upgrade_package("CubeSoft.CubePDF"))

  @patch(f"{MODULE}.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="winget", timeout=600))
  def test_timeout_is_failure(self, mock_run):
    self.assertFalse(upgrade_package("CubeSoft.CubePDF"))

  @patch(f"{MODULE}.subprocess.run", side_effect=FileNotFoundError("winget"))
  def test_missing_winget_is_failure(self, mock_run):
    self.assertFalse(upgrade_package("CubeSoft.CubePDF"))


class TestPostUpgradeComment(unittest.TestCase):
  def _issue(self):
    issue = MagicMock()
    issue.get_markdown_computer_name.return_value = "host-md"
    return issue

  def test_heading_and_columns(self):
    issue = self._issue()
    rows = [{"Name": "CubePDF", "Id": "CubeSoft.CubePDF", "Installed": "1.0", "Latest": "2.0", "Result": "updated"}]
    post_upgrade_comment(issue, "host", rows)
    issue.get_markdown_computer_name.assert_called_once_with("host")
    self.assertEqual(
      issue.comment.call_args[0][0],
      "## host-md : winget upgrade\n\n"
      "| Name | ID | Installed Version | Latest Version | Result |\n"
      "| --- | --- | --- | --- | --- |\n"
      "| CubePDF | CubeSoft.CubePDF | 1.0 | 2.0 | updated |",
    )

  def test_escapes_pipes_and_newlines(self):
    issue = self._issue()
    rows = [{"Name": "A|B\nC", "Id": "Vendor.A", "Installed": "1", "Latest": "2", "Result": "failed"}]
    post_upgrade_comment(issue, "host", rows)
    self.assertIn("| A\\|B C | Vendor.A | 1 | 2 | failed |", issue.comment.call_args[0][0])


class TestRunWingetUpgrade(unittest.TestCase):
  def setUp(self):
    self.issue = MagicMock()
    self.issue.get_markdown_computer_name.return_value = "host-md"
    self.mocks = {
      "load_allowlist": MagicMock(return_value={"vendor.a", "vendor.b"}),
      "get_winget_outdated": MagicMock(return_value=[_pkg("Vendor.A"), _pkg("Vendor.B")]),
      "get_winget_pinned_ids": MagicMock(return_value=set()),
      "upgrade_package": MagicMock(return_value=True),
    }
    for name, mock in self.mocks.items():
      patcher = patch(f"{MODULE}.{name}", mock)
      patcher.start()
      self.addCleanup(patcher.stop)
    patcher = patch("builtins.print")
    self.mock_print = patcher.start()
    self.addCleanup(patcher.stop)

  def _comment(self):
    self.issue.comment.assert_called_once()
    return self.issue.comment.call_args[0][0]

  def _printed(self):
    return "\n".join(str(c.args[0]) for c in self.mock_print.call_args_list)

  def test_no_allowlist_makes_no_calls_and_posts_nothing(self):
    self.mocks["load_allowlist"].return_value = set()
    run_winget_upgrade(self.issue, "host")
    self.mocks["get_winget_outdated"].assert_not_called()
    self.mocks["get_winget_pinned_ids"].assert_not_called()
    self.mocks["upgrade_package"].assert_not_called()
    self.issue.comment.assert_not_called()

  def test_outdated_lookup_failure_returns_quietly(self):
    self.mocks["get_winget_outdated"].return_value = None
    run_winget_upgrade(self.issue, "host")
    self.mocks["upgrade_package"].assert_not_called()
    self.issue.comment.assert_not_called()

  def test_allowlisted_but_not_outdated_posts_nothing(self):
    self.mocks["get_winget_outdated"].return_value = [_pkg("Vendor.Other")]
    run_winget_upgrade(self.issue, "host")
    self.mocks["get_winget_pinned_ids"].assert_not_called()
    self.issue.comment.assert_not_called()

  def test_updates_targets_and_posts_one_comment(self):
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A"), _pkg("Vendor.B")], []]
    run_winget_upgrade(self.issue, "host")
    self.assertEqual([c.args[0] for c in self.mocks["upgrade_package"].call_args_list], ["Vendor.A", "Vendor.B"])
    comment = self._comment()
    self.assertIn("## host-md : winget upgrade", comment)
    self.assertIn("| name-Vendor.A | Vendor.A | 1.0 | 2.0 | updated |", comment)
    self.assertIn("| name-Vendor.B | Vendor.B | 1.0 | 2.0 | updated |", comment)

  def test_pin_lookup_receives_only_allowlisted_ids(self):
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A"), _pkg("Vendor.X")], []]
    run_winget_upgrade(self.issue, "host")
    self.mocks["get_winget_pinned_ids"].assert_called_once_with({"Vendor.A"})

  def test_still_outdated_after_zero_exit_is_failed(self):
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A"), _pkg("Vendor.B")], [_pkg("Vendor.A")]]
    run_winget_upgrade(self.issue, "host")
    comment = self._comment()
    self.assertIn("| name-Vendor.A | Vendor.A | 1.0 | 2.0 | failed |", comment)
    self.assertIn("| name-Vendor.B | Vendor.B | 1.0 | 2.0 | updated |", comment)

  def test_verification_matches_ids_case_insensitively(self):
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A")], [_pkg("VENDOR.A")]]
    run_winget_upgrade(self.issue, "host")
    self.assertIn("| name-Vendor.A | Vendor.A | 1.0 | 2.0 | failed |", self._comment())

  def test_failed_upgrade_does_not_stop_remaining_packages(self):
    self.mocks["upgrade_package"].side_effect = [False, True]
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A"), _pkg("Vendor.B")], [_pkg("Vendor.A")]]
    run_winget_upgrade(self.issue, "host")
    self.assertEqual(self.mocks["upgrade_package"].call_count, 2)
    comment = self._comment()
    self.assertIn("| name-Vendor.A | Vendor.A | 1.0 | 2.0 | failed |", comment)
    self.assertIn("| name-Vendor.B | Vendor.B | 1.0 | 2.0 | updated |", comment)

  def test_failed_upgrade_stays_failed_when_verification_finds_it_gone(self):
    self.mocks["upgrade_package"].return_value = False
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A")], []]
    run_winget_upgrade(self.issue, "host")
    self.assertIn("| name-Vendor.A | Vendor.A | 1.0 | 2.0 | failed |", self._comment())

  def test_unavailable_verification_is_failed_could_not_verify(self):
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A")], None]
    run_winget_upgrade(self.issue, "host")
    self.assertIn("| name-Vendor.A | Vendor.A | 1.0 | 2.0 | failed (could not verify) |", self._comment())

  def test_pinned_and_manual_are_skipped_and_reported(self):
    self.mocks["load_allowlist"].return_value = {"vendor.a", "vendor.pin", "vendor.manual"}
    self.mocks["get_winget_outdated"].side_effect = [
      [_pkg("Vendor.A"), _pkg("Vendor.Pin"), _pkg("Vendor.Manual", auto_updatable=False), _pkg("Vendor.NotListed")],
      [],
    ]
    self.mocks["get_winget_pinned_ids"].return_value = {"Vendor.Pin"}
    run_winget_upgrade(self.issue, "host")
    self.assertEqual([c.args[0] for c in self.mocks["upgrade_package"].call_args_list], ["Vendor.A"])
    comment = self._comment()
    self.assertIn("| name-Vendor.A | Vendor.A | 1.0 | 2.0 | updated |", comment)
    self.assertIn("| name-Vendor.Pin | Vendor.Pin | 1.0 | 2.0 | skipped (pinned) |", comment)
    self.assertIn("| name-Vendor.Manual | Vendor.Manual | 1.0 | 2.0 | skipped (manual update required) |", comment)
    self.assertNotIn("Vendor.NotListed", comment)

  def test_only_skipped_posts_without_upgrading_or_verifying(self):
    self.mocks["get_winget_outdated"].return_value = [_pkg("Vendor.A")]
    self.mocks["get_winget_pinned_ids"].return_value = {"Vendor.A"}
    run_winget_upgrade(self.issue, "host")
    self.mocks["upgrade_package"].assert_not_called()
    self.assertEqual(self.mocks["get_winget_outdated"].call_count, 1)
    self.assertIn("| name-Vendor.A | Vendor.A | 1.0 | 2.0 | skipped (pinned) |", self._comment())

  def test_pin_list_failure_upgrades_nothing_and_posts_nothing(self):
    self.mocks["get_winget_pinned_ids"].side_effect = WingetPinListError("fail")
    run_winget_upgrade(self.issue, "host")
    self.mocks["upgrade_package"].assert_not_called()
    self.issue.comment.assert_not_called()

  def test_dry_run_lists_targets_and_executes_nothing(self):
    with patch.dict(os.environ, {DRY_RUN_ENV: "1"}):
      run_winget_upgrade(self.issue, "host")
    self.mocks["upgrade_package"].assert_not_called()
    self.assertEqual(self.mocks["get_winget_outdated"].call_count, 1)
    self.issue.comment.assert_not_called()
    printed = self._printed()
    self.assertIn("name-Vendor.A", printed)
    self.assertIn("name-Vendor.B", printed)

  def test_dry_run_lists_skipped_packages_with_reasons(self):
    self.mocks["load_allowlist"].return_value = {"vendor.a", "vendor.pin", "vendor.manual"}
    self.mocks["get_winget_outdated"].return_value = [
      _pkg("Vendor.A"), _pkg("Vendor.Pin"), _pkg("Vendor.Manual", auto_updatable=False),
    ]
    self.mocks["get_winget_pinned_ids"].return_value = {"Vendor.Pin"}
    with patch.dict(os.environ, {DRY_RUN_ENV: "1"}):
      run_winget_upgrade(self.issue, "host")
    printed = self._printed()
    self.assertIn("name-Vendor.A (Vendor.A): 1.0 -> 2.0: would upgrade", printed)
    self.assertIn("name-Vendor.Pin (Vendor.Pin): 1.0 -> 2.0: skipped (pinned)", printed)
    self.assertIn("name-Vendor.Manual (Vendor.Manual): 1.0 -> 2.0: skipped (manual update required)", printed)
    self.mocks["upgrade_package"].assert_not_called()
    self.issue.comment.assert_not_called()

  def test_comment_failure_logs_a_post_specific_warning(self):
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A")], []]
    self.issue.comment.side_effect = Exception("api down")
    with self.assertLogs(MODULE, level="WARNING") as logs:
      run_winget_upgrade(self.issue, "host")
    self.assertEqual(
      logs.output,
      [f"WARNING:{MODULE}:Failed to post the winget upgrade results to the Issue: api down"],
    )

  def test_dry_run_only_with_value_one(self):
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A")], []]
    with patch.dict(os.environ, {DRY_RUN_ENV: "0"}):
      run_winget_upgrade(self.issue, "host")
    self.mocks["upgrade_package"].assert_called_once_with("Vendor.A")

  def test_comment_failure_does_not_propagate(self):
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A")], []]
    self.issue.comment.side_effect = Exception("api down")
    run_winget_upgrade(self.issue, "host")
    self.assertEqual(self._printed().count("name-Vendor.A (Vendor.A): 1.0 -> 2.0: updated"), 1)

  def test_unexpected_error_does_not_propagate(self):
    self.mocks["get_winget_outdated"].side_effect = RuntimeError("boom")
    run_winget_upgrade(self.issue, "host")
    self.issue.comment.assert_not_called()

  def test_unexpected_error_after_upgrades_started_prints_rows_so_far(self):
    self.mocks["upgrade_package"].side_effect = [True, RuntimeError("boom")]
    run_winget_upgrade(self.issue, "host")
    self.issue.comment.assert_not_called()
    self.assertIn("name-Vendor.A (Vendor.A): 1.0 -> 2.0: unverified", self._printed())

  def test_non_allowlisted_package_is_never_upgraded_or_commented(self):
    self.mocks["get_winget_outdated"].side_effect = [[_pkg("Vendor.A"), _pkg("Vendor.X")], []]
    run_winget_upgrade(self.issue, "host")
    self.mocks["upgrade_package"].assert_called_once_with("Vendor.A")
    self.assertNotIn("Vendor.X", self._comment())


if __name__ == "__main__":
  unittest.main()
