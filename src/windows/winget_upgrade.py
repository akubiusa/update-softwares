import logging
import os
import subprocess
import textwrap

from .winget_outdated import (
  WingetPinListError,
  _safe_print,
  classify,
  get_winget_outdated,
  get_winget_pinned_ids,
)

logger = logging.getLogger(__name__)

ALLOWLIST_PATH = "data/winget_auto_update.txt"
UPGRADE_TIMEOUT_SECONDS = 600
DRY_RUN_ENV = "UPDATE_SOFTWARES_WINGET_DRY_RUN"

SKIP_PINNED = "pinned"
SKIP_MANUAL = "manual update required"


def load_allowlist(path=ALLOWLIST_PATH):
  """Read the package IDs that may be upgraded automatically.

  One ID per line; blank lines and lines starting with "#" are ignored.

  Args:
    path: Allowlist file path.

  Returns:
    set[str]: Lowercased package IDs. Empty when the file is missing or unreadable, which keeps the feature off.
  """
  try:
    with open(path, "r", encoding="utf-8-sig") as f:
      lines = f.read().splitlines()
  except FileNotFoundError:
    return set()
  except (OSError, UnicodeDecodeError) as e:
    logger.warning("Skipped winget auto upgrade: failed to read %s (%s)", path, e)
    return set()

  stripped = (line.strip() for line in lines)
  return {line.lower() for line in stripped if line and not line.startswith("#")}


def select_targets(outdated, pinned_ids, allowlist):
  """Pick the allowlisted outdated packages to upgrade and those to skip.

  Args:
    outdated: Return value of get_winget_outdated().
    pinned_ids: Set of pinned package IDs (exact IDs as in outdated).
    allowlist: Return value of load_allowlist().

  Returns:
    tuple[list[dict], list[tuple[dict, str]]]: (targets, skipped as (package, reason)), both in the order of outdated.
  """
  allowed = [p for p in outdated if p["Id"].lower() in allowlist]
  targets, manual = classify(allowed, pinned_ids)
  skipped = []
  for p in allowed:
    if p["Id"] in pinned_ids:
      skipped.append((p, SKIP_PINNED))
    elif any(p is m for m in manual):
      skipped.append((p, SKIP_MANUAL))
  return targets, skipped


def upgrade_package(package_id):
  """Upgrade exactly one winget package without any prompt.

  Args:
    package_id: The winget package ID.

  Returns:
    bool: True only when winget exited with code 0. Whether the package is really up to date is verified by the caller.
  """
  command = [
    "winget", "upgrade", "--id", package_id, "-e", "--source", "winget",
    "--silent", "--accept-source-agreements", "--accept-package-agreements", "--disable-interactivity",
  ]
  try:
    result = subprocess.run(
      command,
      stdin=subprocess.DEVNULL,
      capture_output=True,
      text=True,
      encoding="utf-8",
      errors="replace",
      timeout=UPGRADE_TIMEOUT_SECONDS,
    )
  except (OSError, subprocess.TimeoutExpired) as e:
    logger.error("winget upgrade failed for %s: %s", package_id, e)
    return False

  if result.returncode != 0:
    logger.error("winget upgrade for %s exited with code %s", package_id, result.returncode)
    return False
  return True


def _cell(value):
  """Make a value safe for a Markdown table cell."""
  return str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def post_upgrade_comment(github_issue, hostname, rows):
  """Comment the winget upgrade results on the GitHub Issue.

  Args:
    github_issue: The GitHubIssue to comment on.
    hostname: Host name of the running machine.
    rows: Dictionaries with Name / Id / Installed / Latest / Result.

  Raises:
    Exception: Whatever `GitHubIssue.comment` raises; the caller logs it.
  """
  table = ["| Name | ID | Installed Version | Latest Version | Result |", "| --- | --- | --- | --- | --- |"]
  for row in rows:
    cells = (row["Name"], row["Id"], row["Installed"], row["Latest"], row["Result"])
    table.append("| " + " | ".join(_cell(c) for c in cells) + " |")
  comment_body = textwrap.dedent("""
  ## {markdown_computer_name} : winget upgrade

  {table}
  """).strip().format(
    markdown_computer_name=github_issue.get_markdown_computer_name(hostname),
    table="\n".join(table),
  )
  github_issue.comment(comment_body)


def _row(package, result):
  return {
    "Name": package["Name"],
    "Id": package["Id"],
    "Installed": package["Installed"],
    "Latest": package["Latest"],
    "Result": result,
  }


def _show_rows(title, rows):
  """Print the rows to the console and log them at DEBUG (INFO would show up twice on the console)."""
  lines = [title]
  lines += [f" - {r['Name']} ({r['Id']}): {r['Installed']} -> {r['Latest']}: {r['Result']}" for r in rows]
  for line in lines:
    _safe_print(line)
    logger.debug(line)


def run_winget_upgrade(github_issue, hostname):
  """Upgrade the allowlisted winget packages, verify the result and comment it on the Issue.

  Does nothing without an allowlist. A pinned package is never upgraded, and an unknown pin state upgrades nothing.
  With UPDATE_SOFTWARES_WINGET_DRY_RUN=1 it only prints the targets and skipped packages: nothing is upgraded or posted.
  Failures are only logged; no exception propagates to the caller.

  Args:
    github_issue: The GitHubIssue to comment on.
    hostname: Host name of the running machine.
  """
  rows = []
  shown = False
  try:
    allowlist = load_allowlist()
    if not allowlist:
      return

    outdated = get_winget_outdated()
    if outdated is None:
      logger.warning("Skipped winget auto upgrade: the outdated packages could not be determined")
      return

    allowed_ids = {p["Id"] for p in outdated if p["Id"].lower() in allowlist}
    if not allowed_ids:
      return

    try:
      pinned_ids = get_winget_pinned_ids(allowed_ids)
    except WingetPinListError as e:
      logger.warning("Skipped winget auto upgrade: pinned packages are unknown (%s)", e)
      return

    targets, skipped = select_targets(outdated, pinned_ids, allowlist)
    skipped_rows = [_row(p, f"skipped ({reason})") for p, reason in skipped]

    if os.environ.get(DRY_RUN_ENV) == "1":
      _show_rows("Dry run: winget packages that would be upgraded", [_row(p, "would upgrade") for p in targets])
      _show_rows("Dry run: winget packages that would be skipped", skipped_rows)
      return

    for p in targets:
      _safe_print(f"Upgrading winget package {p['Name']} ({p['Id']})...")
      rows.append(_row(p, "unverified" if upgrade_package(p["Id"]) else "failed"))

    if targets:
      remaining = get_winget_outdated()
      remaining_ids = None if remaining is None else {p["Id"].lower() for p in remaining}
      for row in rows:
        if row["Result"] != "unverified":
          continue
        if remaining_ids is None:
          row["Result"] = "failed (could not verify)"
        elif row["Id"].lower() in remaining_ids:
          row["Result"] = "failed"
        else:
          row["Result"] = "updated"

    rows += skipped_rows
    if not rows:
      return
    _show_rows("winget upgrade results:", rows)
    shown = True
    try:
      post_upgrade_comment(github_issue, hostname, rows)
    except Exception as e:
      logger.warning("Failed to post the winget upgrade results to the Issue: %s", e)
  except Exception as e:
    logger.warning("Failed to upgrade winget packages: %s", e)
    if rows and not shown:
      _show_rows("winget upgrade results so far:", rows)
