import logging
import os
import random
import re
import requests
import time

logger = logging.getLogger(__name__)

class GitHubIssue:
  body = None
  software_updates = None
  initial_body_state = None
  pending_updates = None
  # The retry constants below are shared with book000/calculate-storage, which writes to the same Issue.
  MAX_UPDATE_ATTEMPTS = 3
  RETRY_BASE_WAIT_SECONDS = 0.5
  # Hosts that start together would retry in lockstep and keep colliding with fixed waits.
  RETRY_JITTER_RANGE = (0.5, 1.5)
  RECORD_MARKER = "<!-- update-softwares-record -->"
  RECORD_MAX_BYTES = 1024
  # The Issue may be public, so only comments from accounts trusted to write it are read as records.
  TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR")
  COMMENTS_PER_PAGE = 100
  status_mapping = {
    "success": "✅",
    "running": "⏳",
    "failed": "🔴",
  }

  row_regex = re.compile(r"(?P<markdown>.*) <!-- update-softwares#(?P<computer_name>.+)#(?P<package_manager>.+) -->")

  def __init__(self, repo_name, issue_number, github_token):
    self.repo_name = repo_name
    self.issue_number = issue_number
    self.github_token = github_token
    self.pending_updates = {}
    self.record_comment_ids = {}
    self.written_records = {}

    self.body = self.__get_issue_body()
    self.initial_body_state = self.body
    self.software_updates = self.__get_software_update_rows()

  def get_package_managers(self, computer_name):
    package_managers = []
    for software_update in self.software_updates:
      if software_update["computer_name"] == computer_name:
        package_managers.append(software_update["package_manager"])

    return package_managers

  def _get_checkmark(self, status, os_eol_critical=False):
    """
    Get the checkmark for a status and EOL state.
    
    Args:
      status: One of "success", "running", "failed"
      os_eol_critical: Whether EOL is critical (already past or less than 90 days away)
      
    Returns:
      str: The checkmark string
    """
    if os_eol_critical:
      return "🔴"
    return self.status_mapping.get(status, status)
  
  def _build_markdown_row(self, software_update):
    """
    Build a Markdown table row from software update information.
    
    Args:
      software_update: Software update information dictionary
      
    Returns:
      str: The formatted Markdown table row
    """
    markdown = software_update["markdown"]
    
    # The row has an OS EOL column only in the new format
    if "os_eol" in markdown:
      return "| " + " | ".join([
        markdown["checkmark"],
        markdown["computer_name"],
        markdown["operation_system"],
        markdown["package_manager"],
        markdown["upgraded"],
        markdown["failed"],
        markdown["os_eol"]
      ]) + " |"
    else:
      return "| " + " | ".join([
        markdown["checkmark"],
        markdown["computer_name"],
        markdown["operation_system"],
        markdown["package_manager"],
        markdown["upgraded"],
        markdown["failed"]
      ]) + " |"

  def update_software_update_row(self, computer_name, package_manager, status, upgraded, failed, os_eol=None, os_eol_critical=False, operation_system=None):
    if status not in self.status_mapping:
      raise Exception(f"Invalid status: {status}. Valid values are {list(self.status_mapping.keys())}")

    checkmark = self._get_checkmark(status, os_eol_critical)

    for software_update in self.software_updates:
      if software_update["computer_name"] == computer_name and software_update["package_manager"] == package_manager:
        software_update["markdown"]["checkmark"] = checkmark
        software_update["markdown"]["upgraded"] = upgraded
        software_update["markdown"]["failed"] = failed

        if os_eol is not None:
          software_update["markdown"]["os_eol"] = os_eol

        if operation_system is not None:
          software_update["markdown"]["operation_system"] = operation_system

        software_update["markdown"]["raw"] = self._build_markdown_row(software_update)

        return True

    return False

  def _jittered(self, seconds):
    return seconds * random.uniform(*self.RETRY_JITTER_RANGE)

  def _api_headers(self):
    return {"Authorization": f"token {self.github_token}"}

  def _to_row_line(self, software_update):
    return software_update["markdown"]["raw"] + f" <!-- update-softwares#{software_update['computer_name']}#{software_update['package_manager']} -->"

  def _list_issue_comments(self):
    comments = []
    page = 1
    while True:
      response = requests.get(
        f"https://api.github.com/repos/{self.repo_name}/issues/{self.issue_number}/comments",
        headers=self._api_headers(),
        params={"per_page": self.COMMENTS_PER_PAGE, "page": page}
      )
      if response.status_code != 200:
        raise Exception(f"Failed to list issue comments: {response.text}")

      page_comments = response.json()
      comments.extend(page_comments)
      if len(page_comments) < self.COMMENTS_PER_PAGE:
        return comments
      page += 1

  def _write_record(self, computer_name, package_manager, row_line):
    """
    Create or edit this runner's record comment for one row.

    The record must be written before the Issue body PATCH so that it is never older than the body row.
    Only the runner that owns the (computer_name, package_manager) key writes its record comment,
    and it skips the write when the row line is the one it wrote last.
    """
    key = (computer_name, package_manager)
    if self.written_records.get(key) == row_line:
      return

    body = (
      f"{self.RECORD_MARKER}\n"
      "Result record used to restore this row of the Issue table if it is overwritten by a concurrent update.\n\n"
      f"{row_line}"
    )

    comment_id = self.record_comment_ids.get(key)
    if comment_id is not None:
      response = requests.patch(
        f"https://api.github.com/repos/{self.repo_name}/issues/comments/{comment_id}",
        headers=self._api_headers(),
        json={"body": body}
      )
      if response.status_code == 200:
        self.written_records[key] = row_line
        return
      if response.status_code != 404:
        raise Exception(f"Failed to write record comment: {response.text}")

    response = requests.post(
      f"https://api.github.com/repos/{self.repo_name}/issues/{self.issue_number}/comments",
      headers=self._api_headers(),
      json={"body": body}
    )
    if response.status_code != 201:
      raise Exception(f"Failed to write record comment: {response.text}")
    self.record_comment_ids[key] = response.json()["id"]
    self.written_records[key] = row_line

  def _read_records(self, comments, body_keys):
    """
    Pick the latest valid record per row key out of the Issue comments.

    Comments are untrusted input: a record counts only if it carries the exact marker line,
    is at most RECORD_MAX_BYTES, comes from a trusted author association, parses into one row
    and names a row that already exists in the body (a record never adds a row).
    A comment with the marker that fails these checks is skipped with a warning.

    Returns:
      dict: {(computer_name, package_manager): software_update} of the latest record per key
        (latest update time, then highest comment id).
    """
    records = {}
    record_order = {}
    for comment in comments:
      lines = [line.strip() for line in (comment.get("body") or "").splitlines() if line.strip()]
      if not lines or lines[0] != self.RECORD_MARKER:
        continue

      rows = self._get_software_update_rows_from_body(lines[-1]) if len(lines) > 1 else []
      valid = (
        len(rows) == 1
        and len((comment.get("body") or "").encode("utf-8")) <= self.RECORD_MAX_BYTES
        and comment.get("author_association") in self.TRUSTED_ASSOCIATIONS
        and (rows[0]["computer_name"], rows[0]["package_manager"]) in body_keys
      )
      if not valid:
        logger.warning(f"Skipped an invalid record comment (id {comment.get('id')})")
        continue

      key = (rows[0]["computer_name"], rows[0]["package_manager"])
      order = (comment.get("updated_at") or "", comment["id"])
      if key not in record_order or order > record_order[key]:
        record_order[key] = order
        records[key] = rows[0]

    return records

  def atomic_update_with_retry(self, computer_name, package_manager, status, upgraded, failed, os_eol=None, os_eol_critical=False, max_retries=MAX_UPDATE_ATTEMPTS, operation_system=None):
    """
    Update this host's row of the Issue body and restore rows that concurrent runs lost.

    The whole-body PATCH cannot be made conditional, so each attempt first writes this runner's
    record comment, then merges the latest body with the records of all runners, PATCHes it and
    verifies the result against the body and the records read again. A stale PATCH of any runner
    that reverts another runner's row is therefore detected and repaired by the next attempt.

    Raises:
      Exception: When this host's row is not reflected after max_retries attempts, or an API call keeps failing.
    """
    own_key = (computer_name, package_manager)
    for retry_count in range(max_retries):
      try:
        # Get the latest issue body to check for conflicts
        current_body = self.__get_issue_body()

        # Parse the current software updates from the latest body
        current_software_updates = self._get_software_update_rows_from_body(current_body)

        # Find and update the specific row
        updated = False
        expected_raw = None
        own_software_update = None
        for software_update in current_software_updates:
          if software_update["computer_name"] == computer_name and software_update["package_manager"] == package_manager:
            # Update the status
            checkmark = self._get_checkmark(status, os_eol_critical)

            software_update["markdown"]["checkmark"] = checkmark
            software_update["markdown"]["upgraded"] = upgraded
            software_update["markdown"]["failed"] = failed

            if os_eol is not None:
              software_update["markdown"]["os_eol"] = os_eol

            if operation_system is not None:
              software_update["markdown"]["operation_system"] = operation_system

            software_update["markdown"]["raw"] = self._build_markdown_row(software_update)
            expected_raw = software_update["markdown"]["raw"]
            own_software_update = software_update
            updated = True
            break

        if not updated:
          raise Exception(f"No matching software update row found for {computer_name}#{package_manager}")

        self._write_record(computer_name, package_manager, self._to_row_line(own_software_update))

        body_keys = {(u["computer_name"], u["package_manager"]) for u in current_software_updates}
        records = self._read_records(self._list_issue_comments(), body_keys)
        restored_keys = []
        for software_update in current_software_updates:
          key = (software_update["computer_name"], software_update["package_manager"])
          record = records.get(key)
          if key != own_key and record is not None and record["markdown"]["raw"] != software_update["markdown"]["raw"]:
            software_update["markdown"] = record["markdown"]
            restored_keys.append(key)

        # Build the new body with updated content
        new_body = self._build_updated_body(current_body, current_software_updates)

        # Attempt to update the issue
        response = requests.patch(
          f"https://api.github.com/repos/{self.repo_name}/issues/{self.issue_number}",
          headers=self._api_headers(),
          json={
            "body": new_body
          }
        )

        if response.status_code != 200:
          raise Exception(f"Failed to update issue body: {response.text}")

        # A concurrent host's PATCH built from an older body can overwrite ours even though we got 200.
        # Records are written before their owner's PATCH, so a PATCH that lands before this read is detected here.
        reread_updates = self._get_software_update_rows_from_body(self.__get_issue_body())
        reread_raw = {}
        for u in reread_updates:
          reread_raw.setdefault((u["computer_name"], u["package_manager"]), u["markdown"]["raw"])
        actual_raw = reread_raw.get(own_key)
        if actual_raw != expected_raw:
          raise Exception(
            f"Verification failed: row for {computer_name}#{package_manager} was not reflected. "
            f"expected: {expected_raw!r}, actual: {actual_raw!r}"
          )

        reread_records = self._read_records(self._list_issue_comments(), set(reread_raw))
        mismatched_keys = [
          key for key, record in reread_records.items()
          if key != own_key and reread_raw[key] != record["markdown"]["raw"]
        ]
        if mismatched_keys:
          mismatched = ", ".join(f"{c}#{p}" for c, p in mismatched_keys)
          if retry_count < max_retries - 1:
            raise Exception(f"Verification failed: rows were not reflected for {mismatched}")
          logger.warning(f"Rows of other hosts do not match their records after the update: {mismatched}")

        if restored_keys:
          logger.info("Restored rows from records: " + ", ".join(f"{c}#{p}" for c, p in restored_keys))

        self.body = new_body
        self.software_updates = current_software_updates
        return True

      except Exception as e:
        if retry_count == max_retries - 1:
          # Last retry failed, propagate the exception
          raise e
        else:
          # Wait briefly before retrying to reduce contention
          time.sleep(self._jittered(self.RETRY_BASE_WAIT_SECONDS * (retry_count + 1)))
          continue

    return False

  def try_update_row(self, computer_name, package_manager, status, upgraded, failed, os_eol=None, os_eol_critical=False, operation_system=None, final=False):
    """
    Update this host's row without ever raising, so that a failed report never stops the upgrade.

    Args:
      final: True for the last update of a run. It gets one more full attempt and, when that fails too,
        is reported on the Issue as a row-update failure that is separate from the upgrade result.

    Returns:
      bool: True when the row was reflected.
    """
    def attempt():
      return self.atomic_update_with_retry(
        computer_name=computer_name,
        package_manager=package_manager,
        status=status,
        upgraded=upgraded,
        failed=failed,
        os_eol=os_eol,
        os_eol_critical=os_eol_critical,
        operation_system=operation_system,
      )

    try:
      return attempt()
    except Exception as e:
      error = e

    if not final:
      logger.warning(f"Failed to reflect the Issue row for {computer_name}#{package_manager}: {error}")
      return False

    time.sleep(self._jittered(self.RETRY_BASE_WAIT_SECONDS * (self.MAX_UPDATE_ATTEMPTS + 1)))
    try:
      return attempt()
    except Exception as e:
      error = e

    message = f"Failed to reflect the Issue row for {computer_name}#{package_manager} (the upgrade result is not affected)"
    logger.error(f"{message}: {error}")
    try:
      self.comment(message)
    except Exception as e:
      logger.warning(f"Failed to post the row update failure comment: {e}")
    return False

  def _build_updated_body(self, body, software_updates):
    """Build the updated issue body with the modified software updates."""
    rows = body.split("\n")
    new_rows = []
    for row in rows:
      m = self.row_regex.match(row)
      if m is None or not self._get_software_update_rows_from_body(row):
        new_rows.append(row)
        continue

      computer_name = m.group("computer_name")
      package_manager = m.group("package_manager")
      for software_update in software_updates:
        if software_update["computer_name"] == computer_name and software_update["package_manager"] == package_manager:
          new_rows.append(self._to_row_line(software_update))
          break
      else:
        new_rows.append(row)

    return "\n".join(new_rows)

  def _get_software_update_rows_from_body(self, body):
    """Parse software update rows from a given body content."""
    software_updates = []
    lines = body.split("\n")

    for line in lines:
      m = self.row_regex.match(line)
      if m is None:
        continue

      markdown = m.group("markdown")
      if r"\|" in markdown:
        continue
      split_markdown = markdown.split("|")
      
      # Supports 8 columns (old format) and 9 columns (new format with OS EOL)
      if len(split_markdown) == 8:
        checkmark = split_markdown[1].strip()
        view_computer_name = split_markdown[2].strip()
        operation_system = split_markdown[3].strip()
        package_manager = split_markdown[4].strip()
        upgraded = split_markdown[5].strip()
        failed = split_markdown[6].strip()
        
        software_updates.append({
          "markdown": {
            "checkmark": checkmark,
            "computer_name": view_computer_name,
            "operation_system": operation_system,
            "package_manager": package_manager,
            "upgraded": upgraded,
            "failed": failed,
            "raw": markdown
          },
          "computer_name": m.group("computer_name"),
          "package_manager": m.group("package_manager")
        })
      elif len(split_markdown) == 9:
        checkmark = split_markdown[1].strip()
        view_computer_name = split_markdown[2].strip()
        operation_system = split_markdown[3].strip()
        package_manager = split_markdown[4].strip()
        upgraded = split_markdown[5].strip()
        failed = split_markdown[6].strip()
        os_eol = split_markdown[7].strip()
        
        software_updates.append({
          "markdown": {
            "checkmark": checkmark,
            "computer_name": view_computer_name,
            "operation_system": operation_system,
            "package_manager": package_manager,
            "upgraded": upgraded,
            "failed": failed,
            "os_eol": os_eol,
            "raw": markdown
          },
          "computer_name": m.group("computer_name"),
          "package_manager": m.group("package_manager")
        })
      else:
        # Skip rows with an unsupported number of columns
        continue

    return software_updates

  def update_issue_body(self):
    # Fetch the latest Issue body to reduce conflicts with concurrent runs
    self.body = self.__get_issue_body()
    
    self.body = self._build_updated_body(self.body, self.software_updates)

    response = requests.patch(
      f"https://api.github.com/repos/{self.repo_name}/issues/{self.issue_number}",
      headers={
        "Authorization" : f"token {self.github_token}"
      },
      json={
        "body": self.body
      }
    )

    if response.status_code != 200:
      raise Exception(f"Failed to update issue body: {response.text}")

    return True

  def get_markdown_computer_name(self, computer_name):
    for software_update in self.software_updates:
      if software_update["computer_name"] == computer_name:
        return software_update["markdown"]["computer_name"]

    raise Exception("Failed to get markdown computer name")

  def comment(self, body):
    response = requests.post(
      f"https://api.github.com/repos/{self.repo_name}/issues/{self.issue_number}/comments",
      headers={
        "Authorization" : f"token {self.github_token}"
      },
      json={
        "body": body
      }
    )
    if response.status_code != 201:
      raise Exception(f"Failed to post comment: {response.text}")

  def __get_issue_body(self):
    url = f"https://api.github.com/repos/{self.repo_name}/issues/{self.issue_number}"
    headers = {
      "Authorization": f"token {self.github_token}"
    }

    response = requests.get(url, headers=headers)
    if response.status_code != 200:
      raise Exception(f"Failed to get issue body: {response.text}")

    return response.json()["body"]

  def __get_software_update_rows(self):
    return self._get_software_update_rows_from_body(self.body)


def is_valid_issue_number(issue_number):
  if issue_number is None:
    return False

  if not issue_number.isdigit():
    return False

  return True

def get_real_hostname():
  if os.name == 'nt':
    return os.environ['COMPUTERNAME']
  else:
    return os.uname()[1]

def get_github_token():
  if not os.path.exists("data/github_token.txt"):
    raise Exception("Please create data/github_token.txt")

  with open("data/github_token.txt", "r", encoding="utf-8") as f:
    return f.read().strip()

def is_root():
    return os.geteuid() == 0

def is_windows():
    """Check if the current environment is Windows"""
    return os.name == 'nt'

def is_linux():
    """Check if the current environment is Linux/Unix"""
    return os.name == 'posix'
