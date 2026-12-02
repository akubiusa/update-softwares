import logging
import unittest
from unittest.mock import patch, MagicMock, call
from src import GitHubIssue


def record_comment(comment_id, row_line, association="OWNER", marker="<!-- update-softwares-record -->", updated_at=None, padding=""):
  """Build a record comment as GitHub returns it from the comments API."""
  comment = {
    "id": comment_id,
    "body": f"{marker}\nResult record used to restore this row.{padding}\n\n{row_line}",
    "author_association": association,
  }
  if updated_at is not None:
    comment["updated_at"] = updated_at
  return comment


def body_patches(mock_patch):
  """PATCH calls on the Issue body (record comment edits go to .../comments/{id})."""
  return [c for c in mock_patch.call_args_list if "/comments/" not in c.args[0]]


def wire_fake_issue(mock_get, mock_patch, initial_body, patch_results=None, comments=None):
  """
  Make the mocked requests behave like a GitHub Issue that stores its body and comments.

  `requests.post` is patched here too (stopped by `patch.stopall` in the test's cleanup) because
  every update creates a record comment.

  Args:
    mock_get: Mock for requests.get.
    mock_patch: Mock for requests.patch.
    initial_body: Body returned until a PATCH is applied.
    patch_results: Per-body-PATCH outcomes in call order; calls beyond the list apply normally.
      None applies the PATCH body, ("status", code) fails with that status code,
      ("overwrite", body) returns 200 but leaves `body` stored (a concurrent host's PATCH won).
      PATCH calls on comments do not consume it.
    comments: Initial comments (dicts with id, body, author_association).

  Returns:
    dict: {"body": stored body, "comments": stored comments, "post": mock for requests.post}
  """
  state = {"body": initial_body, "comments": list(comments or [])}
  results = list(patch_results or [])
  mock_post = patch('src.requests.post').start()
  state["post"] = mock_post

  def fake_get(url, **kwargs):
    response = MagicMock()
    response.status_code = 200
    if url.endswith("/comments"):
      page = kwargs["params"]["page"]
      per_page = kwargs["params"]["per_page"]
      response.json.return_value = state["comments"][(page - 1) * per_page:page * per_page]
    else:
      response.json.return_value = {"body": state["body"]}
    return response

  def fake_post(url, **kwargs):
    comment_id = max([c["id"] for c in state["comments"]] + [0]) + 1
    state["comments"].append({"id": comment_id, "body": kwargs["json"]["body"], "author_association": "OWNER"})
    response = MagicMock()
    response.status_code = 201
    response.json.return_value = {"id": comment_id}
    return response

  def fake_patch(url, **kwargs):
    response = MagicMock()
    response.status_code = 200
    if "/comments/" in url:
      comment = next((c for c in state["comments"] if c["id"] == int(url.rsplit("/", 1)[1])), None)
      if comment is None:
        response.status_code = 404
        response.text = "not found"
      else:
        comment["body"] = kwargs["json"]["body"]
      return response

    result = results.pop(0) if results else None
    if result is None:
      state["body"] = kwargs["json"]["body"]
    elif result[0] == "status":
      response.status_code = result[1]
      response.text = "error"
    else:
      state["body"] = result[1]
    return response

  mock_get.side_effect = fake_get
  mock_patch.side_effect = fake_patch
  mock_post.side_effect = fake_post
  return state


class TestGitHubIssueAtomic(unittest.TestCase):
  def setUp(self):
    self.repo_name = "test/repo"
    self.issue_number = "123"
    self.github_token = "test_token"
    self.addCleanup(patch.stopall)

  @patch('src.requests.get')
  def test_github_issue_initialization(self, mock_get):
    """Test GitHubIssue initialization with atomic update support."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
      "body": "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->\n"
                                      "| ✅ | Computer2 | Windows | scoop | 5 | 0 | <!-- update-softwares#Computer2#scoop -->"
    }
    mock_get.return_value = mock_response

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    self.assertEqual(github_issue.repo_name, self.repo_name)
    self.assertEqual(github_issue.issue_number, self.issue_number)
    self.assertEqual(github_issue.github_token, self.github_token)
    self.assertIsNotNone(github_issue.pending_updates)
    self.assertIsNotNone(github_issue.initial_body_state)
    self.assertEqual(len(github_issue.software_updates), 2)

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_updates_preserve_unrecognized_rows(self, mock_get, mock_patch):
    normal = '| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->'
    other = '| ✅ | Computer2 | Windows | scoop | 5 | 0 | - | <!-- update-softwares#Computer2#scoop -->'
    extra = '| x | Computer3 | Linux | apt | 0 | 0 | - | extra | <!-- update-softwares#Computer3#apt -->'
    short = '| x | Computer4 | Linux | apt | 0 | <!-- update-softwares#Computer4#apt -->'
    escaped = r'| x | Computer5 | Linux\|other | apt | 0 | 0 | <!-- update-softwares#Computer5#apt -->'
    duplicate = '| x | Computer1 | Linux | apt | 0 | 0 | - | extra | <!-- update-softwares#Computer1#apt -->'
    original = '\n'.join(['Header', normal, extra, other, short, escaped, duplicate, 'Footer'])
    updated = normal.replace('⏳', '✅').replace('| 0 | 0 |', '| 3 | 1 |')
    expected = original.replace(normal, updated)
    wire_fake_issue(mock_get, mock_patch, original)

    issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)
    self.assertEqual(len(issue.software_updates), 2)
    issue.atomic_update_with_retry('Computer1', 'apt', 'success', '3', '1')
    self.assertEqual(mock_patch.call_args.kwargs['json']['body'], expected)

    issue.update_issue_body()
    self.assertEqual(mock_patch.call_args.kwargs['json']['body'], expected)

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_with_retry_success(self, mock_get, mock_patch):
    """Test successful atomic update without retry."""
    initial_body = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
    wire_fake_issue(mock_get, mock_patch, initial_body)

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    result = github_issue.atomic_update_with_retry(
      computer_name="Computer1",
      package_manager="apt",
      status="success",
      upgraded="5",
      failed="0"
    )

    self.assertTrue(result)
    mock_patch.assert_called_once()
    self.assertEqual(mock_get.call_count, 5)  # constructor, read, list records, verify body, verify records

    updated_body = mock_patch.call_args[1]['json']['body']
    self.assertEqual(
      updated_body,
      "| ✅ | Computer1 | Linux | apt | 5 | 0 | <!-- update-softwares#Computer1#apt -->"
    )

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_with_retry_overwrites_operation_system(self, mock_get, mock_patch):
    """The OS column is overwritten when operation_system is passed."""
    initial_body = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
    wire_fake_issue(mock_get, mock_patch, initial_body)

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    result = github_issue.atomic_update_with_retry(
      computer_name="Computer1",
      package_manager="apt",
      status="success",
      upgraded="5",
      failed="0",
      operation_system="Ubuntu 22.04.5 LTS",
    )

    self.assertTrue(result)
    updated_body = mock_patch.call_args[1]['json']['body']
    self.assertIn("Ubuntu 22.04.5 LTS", updated_body)
    self.assertNotIn("| Linux |", updated_body)

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_with_retry_keeps_operation_system_when_none(self, mock_get, mock_patch):
    """The existing OS column value is kept when operation_system is omitted."""
    initial_body = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
    wire_fake_issue(mock_get, mock_patch, initial_body)

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    github_issue.atomic_update_with_retry(
      computer_name="Computer1",
      package_manager="apt",
      status="success",
      upgraded="5",
      failed="0",
    )

    updated_body = mock_patch.call_args[1]['json']['body']
    self.assertIn("| Linux |", updated_body)

  @patch('src.requests.get')
  def test_update_software_update_row_overwrites_operation_system(self, mock_get):
    """update_software_update_row() overwrites operation_system."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
      "body": "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
    }
    mock_get.return_value = mock_response

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    result = github_issue.update_software_update_row(
      computer_name="Computer1",
      package_manager="apt",
      status="success",
      upgraded="5",
      failed="0",
      operation_system="Ubuntu 22.04.5 LTS",
    )

    self.assertTrue(result)
    updated_row = next(
      su for su in github_issue.software_updates
      if su["computer_name"] == "Computer1" and su["package_manager"] == "apt"
    )
    self.assertEqual(updated_row["markdown"]["operation_system"], "Ubuntu 22.04.5 LTS")
    self.assertIn("Ubuntu 22.04.5 LTS", updated_row["markdown"]["raw"])

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_with_retry_overwrites_operation_system_new_format(self, mock_get, mock_patch):
    """operation_system is overwritten for rows in the new format (with an os_eol column) as well."""
    initial_body = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | 不明 | <!-- update-softwares#Computer1#apt -->"
    wire_fake_issue(mock_get, mock_patch, initial_body)

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    github_issue.atomic_update_with_retry(
      computer_name="Computer1",
      package_manager="apt",
      status="success",
      upgraded="5",
      failed="0",
      os_eol="2027-04-30 (300 日後)",
      operation_system="Ubuntu 22.04.5 LTS",
    )

    updated_body = mock_patch.call_args[1]['json']['body']
    self.assertIn("Ubuntu 22.04.5 LTS", updated_body)
    self.assertIn("2027-04-30", updated_body)

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_with_retry_on_failure(self, mock_get, mock_patch):
    """Test atomic update with retry on API failure."""
    initial_body = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
    # Fail first (409 Conflict), succeed second
    wire_fake_issue(mock_get, mock_patch, initial_body, patch_results=[("status", 409)])

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    with patch('time.sleep'):
      result = github_issue.atomic_update_with_retry(
        computer_name="Computer1",
        package_manager="apt",
        status="failed",
        upgraded="3",
        failed="2"
      )

    self.assertTrue(result)
    self.assertEqual(len(body_patches(mock_patch)), 2)  # Should retry once

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_max_retries_exceeded(self, mock_get, mock_patch):
    """Test atomic update when max retries are exceeded."""
    initial_body = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
    wire_fake_issue(mock_get, mock_patch, initial_body, patch_results=[("status", 500)] * 2)

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    with patch('time.sleep'):
      with self.assertRaises(Exception) as context:
        github_issue.atomic_update_with_retry(
          computer_name="Computer1",
          package_manager="apt",
          status="failed",
          upgraded="0",
          failed="1",
          max_retries=2
        )

    self.assertIn("Failed to update issue body", str(context.exception))
    self.assertEqual(len(body_patches(mock_patch)), 2)  # Should retry max_retries times

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_retries_when_own_row_was_overwritten(self, mock_get, mock_patch):
    """A 200 PATCH whose row was reverted by a concurrent PATCH is retried."""
    initial_body = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
    state = wire_fake_issue(mock_get, mock_patch, initial_body, patch_results=[("overwrite", initial_body)])

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    with patch('time.sleep'):
      result = github_issue.atomic_update_with_retry(
        computer_name="Computer1",
        package_manager="apt",
        status="success",
        upgraded="5",
        failed="0"
      )

    self.assertTrue(result)
    self.assertEqual(len(body_patches(mock_patch)), 2)
    self.assertEqual(
      state["body"],
      "| ✅ | Computer1 | Linux | apt | 5 | 0 | <!-- update-softwares#Computer1#apt -->"
    )

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_raises_when_own_row_never_reflected(self, mock_get, mock_patch):
    """Verification failure on every attempt raises after max_retries PATCH calls."""
    initial_body = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
    wire_fake_issue(mock_get, mock_patch, initial_body, patch_results=[("overwrite", initial_body)] * 2)

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    with patch('time.sleep'):
      with self.assertRaises(Exception) as context:
        github_issue.atomic_update_with_retry(
          computer_name="Computer1",
          package_manager="apt",
          status="success",
          upgraded="5",
          failed="0",
          max_retries=2
        )

    self.assertIn("Verification failed: row for Computer1#apt was not reflected", str(context.exception))
    self.assertEqual(len(body_patches(mock_patch)), 2)

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_retry_keeps_other_hosts_row(self, mock_get, mock_patch):
    """The retried attempt rebuilds from the latest body and keeps the other host's row."""
    row_a_before = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
    row_b_before = "| ⏳ | Computer2 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer2#apt -->"
    row_b_after = "| ✅ | Computer2 | Linux | apt | 7 | 0 | <!-- update-softwares#Computer2#apt -->"
    row_a_after = "| ✅ | Computer1 | Linux | apt | 5 | 0 | <!-- update-softwares#Computer1#apt -->"
    # Host B's stale-base PATCH lands right after host A's PATCH and reverts A's row.
    state = wire_fake_issue(
      mock_get,
      mock_patch,
      row_a_before + "\n" + row_b_before,
      patch_results=[("overwrite", row_a_before + "\n" + row_b_after)],
    )

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    with patch('time.sleep'):
      result = github_issue.atomic_update_with_retry(
        computer_name="Computer1",
        package_manager="apt",
        status="success",
        upgraded="5",
        failed="0"
      )

    self.assertTrue(result)
    self.assertEqual(len(body_patches(mock_patch)), 2)
    self.assertEqual(mock_patch.call_args[1]['json']['body'], row_a_after + "\n" + row_b_after)
    self.assertEqual(state["body"], row_a_after + "\n" + row_b_after)

  @patch('src.requests.get')
  def test_get_software_update_rows_from_body(self, mock_get):
    """Test parsing software update rows from body content."""
    mock_get_response = MagicMock()
    mock_get_response.status_code = 200
    mock_get_response.json.return_value = {"body": "test"}
    mock_get.return_value = mock_get_response

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    test_body = (
      "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->\n"
      "| ✅ | Computer2 | Windows | scoop | 5 | 0 | <!-- update-softwares#Computer2#scoop -->"
    )

    software_updates = github_issue._get_software_update_rows_from_body(test_body)

    self.assertEqual(len(software_updates), 2)

    # Check first entry
    self.assertEqual(software_updates[0]["computer_name"], "Computer1")
    self.assertEqual(software_updates[0]["package_manager"], "apt")
    self.assertEqual(software_updates[0]["markdown"]["checkmark"], "⏳")
    self.assertEqual(software_updates[0]["markdown"]["computer_name"], "Computer1")
    self.assertEqual(software_updates[0]["markdown"]["operation_system"], "Linux")

    # Check second entry
    self.assertEqual(software_updates[1]["computer_name"], "Computer2")
    self.assertEqual(software_updates[1]["package_manager"], "scoop")
    self.assertEqual(software_updates[1]["markdown"]["checkmark"], "✅")
    self.assertEqual(software_updates[1]["markdown"]["upgraded"], "5")

  @patch('src.requests.get')
  def test_build_updated_body(self, mock_get):
    """Test building updated issue body with modified software updates."""
    mock_get_response = MagicMock()
    mock_get_response.status_code = 200
    mock_get_response.json.return_value = {"body": "test"}
    mock_get.return_value = mock_get_response

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    original_body = (
      "# Update Status\n"
      "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->\n"
      "| ✅ | Computer2 | Windows | scoop | 5 | 0 | <!-- update-softwares#Computer2#scoop -->\n"
      "End of document"
    )

    # Parse and modify software updates
    software_updates = github_issue._get_software_update_rows_from_body(original_body)
    software_updates[0]["markdown"]["checkmark"] = "✅"
    software_updates[0]["markdown"]["upgraded"] = "3"
    software_updates[0]["markdown"]["failed"] = "1"
    software_updates[0]["markdown"]["raw"] = "| ✅ | Computer1 | Linux | apt | 3 | 1 |"

    updated_body = github_issue._build_updated_body(original_body, software_updates)

    # Verify the updated body contains the new values
    self.assertIn("| ✅ | Computer1 | Linux | apt | 3 | 1 | <!-- update-softwares#Computer1#apt -->", updated_body)
    self.assertIn("| ✅ | Computer2 | Windows | scoop | 5 | 0 | <!-- update-softwares#Computer2#scoop -->", updated_body)
    self.assertIn("# Update Status", updated_body)
    self.assertIn("End of document", updated_body)

  @patch('src.requests.get')
  def test_parse_body_with_os_eol_column(self, mock_get):
    """Test parsing issue body with OS EOL column."""
    mock_get_response = MagicMock()
    mock_get_response.status_code = 200
    mock_get_response.json.return_value = {"body": "test"}
    mock_get.return_value = mock_get_response

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    # New format (with an OS EOL column)
    body_with_eol = (
      "| ⏳ | Computer1 | Linux | apt | 0 | 0 | 2027/04/30 (500 日後) | <!-- update-softwares#Computer1#apt -->\n"
      "| 🔴 | Computer2 | Windows | scoop | 5 | 0 | **2025/10/14 (50 日後)** | <!-- update-softwares#Computer2#scoop -->"
    )

    software_updates = github_issue._get_software_update_rows_from_body(body_with_eol)

    self.assertEqual(len(software_updates), 2)

    # First entry (with OS EOL)
    self.assertEqual(software_updates[0]["computer_name"], "Computer1")
    self.assertEqual(software_updates[0]["package_manager"], "apt")
    self.assertEqual(software_updates[0]["markdown"]["os_eol"], "2027/04/30 (500 日後)")

    # Second entry (with OS EOL, critical)
    self.assertEqual(software_updates[1]["computer_name"], "Computer2")
    self.assertEqual(software_updates[1]["package_manager"], "scoop")
    self.assertEqual(software_updates[1]["markdown"]["os_eol"], "**2025/10/14 (50 日後)**")

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_with_os_eol(self, mock_get, mock_patch):
    """Test atomic update with OS EOL information."""
    initial_body = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | 不明 | <!-- update-softwares#Computer1#apt -->"
    wire_fake_issue(mock_get, mock_patch, initial_body)

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    result = github_issue.atomic_update_with_retry(
      computer_name="Computer1",
      package_manager="apt",
      status="success",
      upgraded="5",
      failed="0",
      os_eol="2027/04/30 (800 日後)",
      os_eol_critical=False
    )

    self.assertTrue(result)
    mock_patch.assert_called_once()

    updated_body = mock_patch.call_args[1]['json']['body']
    self.assertEqual(
      updated_body,
      "| ✅ | Computer1 | Linux | apt | 5 | 0 | 2027/04/30 (800 日後) | <!-- update-softwares#Computer1#apt -->"
    )

  @patch('src.requests.patch')
  @patch('src.requests.get')
  def test_atomic_update_with_critical_os_eol(self, mock_get, mock_patch):
    """Test atomic update with critical OS EOL (less than 90 days)."""
    initial_body = "| ⏳ | Computer1 | Windows | scoop | 0 | 0 | 不明 | <!-- update-softwares#Computer1#scoop -->"
    wire_fake_issue(mock_get, mock_patch, initial_body)

    github_issue = GitHubIssue(self.repo_name, self.issue_number, self.github_token)

    # Critical EOL turns the checkmark into 🔴
    result = github_issue.atomic_update_with_retry(
      computer_name="Computer1",
      package_manager="scoop",
      status="success",
      upgraded="13",
      failed="0",
      os_eol="**2025/12/31 (20 日後)**",
      os_eol_critical=True
    )

    self.assertTrue(result)
    mock_patch.assert_called_once()

    updated_body = mock_patch.call_args[1]['json']['body']
    self.assertEqual(
      updated_body,
      "| 🔴 | Computer1 | Windows | scoop | 13 | 0 | **2025/12/31 (20 日後)** | <!-- update-softwares#Computer1#scoop -->"
    )

ROW_A_BEFORE = "| ⏳ | Computer1 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer1#apt -->"
ROW_A_AFTER = "| ✅ | Computer1 | Linux | apt | 5 | 0 | <!-- update-softwares#Computer1#apt -->"
ROW_B_BEFORE = "| ⏳ | Computer2 | Linux | apt | 0 | 0 | <!-- update-softwares#Computer2#apt -->"
ROW_B_AFTER = "| ✅ | Computer2 | Linux | apt | 7 | 0 | <!-- update-softwares#Computer2#apt -->"
RECORD_HEADER = (
  "<!-- update-softwares-record -->\n"
  "Result record used to restore this row of the Issue table if it is overwritten by a concurrent update.\n\n"
)


class TestGitHubIssueRecords(unittest.TestCase):
  """Record comments restore rows that a concurrent whole-body PATCH overwrote."""

  def setUp(self):
    self.addCleanup(patch.stopall)
    self.mock_get = patch('src.requests.get').start()
    self.mock_patch = patch('src.requests.patch').start()
    patch('src.time.sleep').start()

  def update_a(self, issue, **kwargs):
    return issue.atomic_update_with_retry(
      computer_name="Computer1", package_manager="apt", status="success", upgraded="5", failed="0", **kwargs
    )

  def new_issue(self, body, **kwargs):
    state = wire_fake_issue(self.mock_get, self.mock_patch, body, **kwargs)
    return GitHubIssue("test/repo", "123", "token"), state

  def test_record_is_posted_before_the_body_patch_and_edited_afterwards(self):
    issue, state = self.new_issue(ROW_A_BEFORE)
    order = []
    post_effect = state["post"].side_effect
    patch_effect = self.mock_patch.side_effect
    state["post"].side_effect = lambda *a, **k: (order.append("post-record"), post_effect(*a, **k))[1]
    self.mock_patch.side_effect = lambda *a, **k: (
      order.append("edit-record" if "/comments/" in a[0] else "patch-body"), patch_effect(*a, **k)
    )[1]

    self.update_a(issue)

    self.assertEqual(order, ["post-record", "patch-body"])
    self.assertEqual(state["comments"][0]["body"], RECORD_HEADER + ROW_A_AFTER)

    issue.atomic_update_with_retry(
      computer_name="Computer1", package_manager="apt", status="failed", upgraded="5", failed="1"
    )

    self.assertEqual(order, ["post-record", "patch-body", "edit-record", "patch-body"])
    self.assertEqual(state["post"].call_count, 1)
    self.assertEqual(len(state["comments"]), 1)
    self.assertEqual(
      state["comments"][0]["body"],
      RECORD_HEADER + "| 🔴 | Computer1 | Linux | apt | 5 | 1 | <!-- update-softwares#Computer1#apt -->"
    )

  def test_stale_row_of_another_host_is_restored_from_its_record(self):
    issue, state = self.new_issue(
      ROW_A_BEFORE + "\n" + ROW_B_BEFORE, comments=[record_comment(1, ROW_B_AFTER)]
    )

    self.assertTrue(self.update_a(issue))

    self.assertEqual(len(body_patches(self.mock_patch)), 1)
    self.assertEqual(state["body"], ROW_A_AFTER + "\n" + ROW_B_AFTER)

  def test_invalid_records_are_ignored(self):
    row_c = "| ✅ | Computer9 | Linux | apt | 9 | 0 | <!-- update-softwares#Computer9#apt -->"
    issue, state = self.new_issue(
      ROW_A_BEFORE + "\n" + ROW_B_BEFORE,
      comments=[
        record_comment(1, ROW_B_AFTER, association="NONE"),
        record_comment(2, ROW_B_AFTER, marker="<!-- other -->"),
        record_comment(3, "| not a row |"),
        record_comment(4, row_c),
      ],
    )

    self.assertTrue(self.update_a(issue))

    self.assertEqual(state["body"], ROW_A_AFTER + "\n" + ROW_B_BEFORE)

  def test_record_with_the_highest_comment_id_wins(self):
    row_b_older = "| ✅ | Computer2 | Linux | apt | 1 | 0 | <!-- update-softwares#Computer2#apt -->"
    issue, state = self.new_issue(
      ROW_A_BEFORE + "\n" + ROW_B_BEFORE,
      comments=[record_comment(5, ROW_B_AFTER), record_comment(2, row_b_older)],
    )

    self.update_a(issue)

    self.assertEqual(state["body"], ROW_A_AFTER + "\n" + ROW_B_AFTER)

  def test_records_are_read_across_pages(self):
    filler = [{"id": i, "body": "hello", "author_association": "OWNER"} for i in range(1, 101)]
    issue, state = self.new_issue(
      ROW_A_BEFORE + "\n" + ROW_B_BEFORE, comments=filler + [record_comment(101, ROW_B_AFTER)]
    )

    self.update_a(issue)

    self.assertEqual(state["body"], ROW_A_AFTER + "\n" + ROW_B_AFTER)
    pages = [c.kwargs["params"]["page"] for c in self.mock_get.call_args_list if c.args[0].endswith("/comments")]
    self.assertIn(2, pages)

  def test_shared_retry_constants_match_calculate_storage(self):
    self.assertEqual(GitHubIssue.MAX_UPDATE_ATTEMPTS, 3)
    self.assertEqual(GitHubIssue.RETRY_BASE_WAIT_SECONDS, 0.5)
    self.assertEqual(GitHubIssue.RETRY_JITTER_RANGE, (0.5, 1.5))
    self.assertEqual(GitHubIssue.TRUSTED_ASSOCIATIONS, ("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"))
    self.assertEqual(GitHubIssue.COMMENTS_PER_PAGE, 100)

  def test_no_wait_before_the_first_attempt(self):
    issue, _ = self.new_issue(ROW_A_BEFORE)

    with patch('src.time.sleep') as sleep:
      self.assertTrue(self.update_a(issue))

    sleep.assert_not_called()

  def test_default_max_attempts_is_three(self):
    issue, state = self.new_issue(ROW_A_BEFORE, patch_results=[("status", 500)] * 5)

    with self.assertRaises(Exception):
      self.update_a(issue)

    self.assertEqual(len(body_patches(self.mock_patch)), 3)

  def test_record_write_is_skipped_when_the_row_is_unchanged(self):
    issue, state = self.new_issue(ROW_A_BEFORE, patch_results=[("status", 409)])

    self.assertTrue(self.update_a(issue))

    self.assertEqual(len(body_patches(self.mock_patch)), 2)
    self.assertEqual(state["post"].call_count, 1)
    self.assertEqual(len(self.mock_patch.call_args_list) - len(body_patches(self.mock_patch)), 0)

  def test_invalid_records_are_skipped_with_a_warning(self):
    issue, state = self.new_issue(
      ROW_A_BEFORE + "\n" + ROW_B_BEFORE,
      comments=[
        record_comment(1, ROW_B_AFTER, association="NONE"),
        record_comment(2, ROW_B_AFTER, padding="x" * 1100),
        record_comment(3, "| not a row |"),
        record_comment(4, ROW_B_AFTER, marker="<!-- other -->"),
      ],
    )

    with self.assertLogs("src", level=logging.WARNING) as logs:
      self.update_a(issue)

    self.assertEqual(
      [r.getMessage() for r in logs.records if "invalid record" in r.getMessage()],
      ["Skipped an invalid record comment (id 1)", "Skipped an invalid record comment (id 2)", "Skipped an invalid record comment (id 3)"] * 2
    )
    self.assertEqual(state["body"], ROW_A_AFTER + "\n" + ROW_B_BEFORE)

  def test_record_with_the_latest_update_time_wins_before_the_comment_id(self):
    row_b_older = "| ✅ | Computer2 | Linux | apt | 1 | 0 | <!-- update-softwares#Computer2#apt -->"
    issue, state = self.new_issue(
      ROW_A_BEFORE + "\n" + ROW_B_BEFORE,
      comments=[
        record_comment(9, row_b_older, updated_at="2026-12-02T08:00:00Z"),
        record_comment(2, ROW_B_AFTER, updated_at="2026-12-02T09:00:00Z"),
      ],
    )

    self.update_a(issue)

    self.assertEqual(state["body"], ROW_A_AFTER + "\n" + ROW_B_AFTER)

  def test_retry_waits_are_jittered_per_attempt(self):
    issue, _ = self.new_issue(ROW_A_BEFORE, patch_results=[("status", 409), ("status", 409)])

    with patch('src.time.sleep') as sleep, patch('src.random.uniform', side_effect=[0.5, 1.5]) as uniform:
      self.assertTrue(self.update_a(issue))

    self.assertEqual(uniform.call_args_list, [call(*issue.RETRY_JITTER_RANGE)] * 2)
    self.assertEqual(
      [c.args[0] for c in sleep.call_args_list],
      [issue.RETRY_BASE_WAIT_SECONDS * 1 * 0.5, issue.RETRY_BASE_WAIT_SECONDS * 2 * 1.5]
    )

  def test_record_create_failure_is_raised_after_max_retries(self):
    issue, state = self.new_issue(ROW_A_BEFORE)
    state["post"].side_effect = lambda *a, **k: MagicMock(status_code=500, text="boom")

    with self.assertRaises(Exception) as context:
      self.update_a(issue, max_retries=2)

    self.assertEqual(str(context.exception), "Failed to write record comment: boom")
    self.assertEqual(state["post"].call_count, 2)
    self.assertEqual(len(body_patches(self.mock_patch)), 0)

  def test_record_edit_failure_is_raised_after_max_retries(self):
    issue, state = self.new_issue(ROW_A_BEFORE)
    self.update_a(issue)
    patch_effect = self.mock_patch.side_effect
    self.mock_patch.side_effect = lambda url, **k: (
      MagicMock(status_code=500, text="boom") if "/comments/" in url else patch_effect(url, **k)
    )

    with self.assertRaises(Exception) as context:
      issue.atomic_update_with_retry(
        computer_name="Computer1", package_manager="apt", status="failed", upgraded="5", failed="1", max_retries=2
      )

    self.assertEqual(str(context.exception), "Failed to write record comment: boom")

  def test_comment_listing_failure_is_raised_after_max_retries(self):
    issue, state = self.new_issue(ROW_A_BEFORE)
    get_effect = self.mock_get.side_effect
    self.mock_get.side_effect = lambda url, **k: (
      MagicMock(status_code=500, text="boom") if url.endswith("/comments") else get_effect(url, **k)
    )

    with self.assertRaises(Exception) as context:
      self.update_a(issue, max_retries=2)

    self.assertEqual(str(context.exception), "Failed to list issue comments: boom")
    self.assertEqual(len(body_patches(self.mock_patch)), 0)

  def test_row_of_another_host_reverted_by_a_stale_patch_is_restored_on_the_next_attempt(self):
    issue, state = self.new_issue(
      ROW_A_BEFORE + "\n" + ROW_B_AFTER,
      patch_results=[("overwrite", ROW_A_AFTER + "\n" + ROW_B_BEFORE)],
      comments=[record_comment(1, ROW_B_AFTER)],
    )

    self.assertTrue(self.update_a(issue))

    self.assertEqual(len(body_patches(self.mock_patch)), 2)
    self.assertEqual(state["body"], ROW_A_AFTER + "\n" + ROW_B_AFTER)

  def test_persistent_mismatch_of_another_host_only_logs_a_warning(self):
    issue, state = self.new_issue(
      ROW_A_BEFORE + "\n" + ROW_B_AFTER,
      patch_results=[("overwrite", ROW_A_AFTER + "\n" + ROW_B_BEFORE)] * 3,
      comments=[record_comment(1, ROW_B_AFTER)],
    )

    with self.assertLogs("src", level=logging.WARNING) as logs:
      self.assertTrue(self.update_a(issue))

    self.assertEqual(len(body_patches(self.mock_patch)), 3)
    self.assertEqual(
      [r.getMessage() for r in logs.records],
      ["Rows of other hosts do not match their records after the update: Computer2#apt"]
    )


class TestTryUpdateRow(unittest.TestCase):
  def setUp(self):
    self.addCleanup(patch.stopall)
    patch('src.requests.get').start().return_value = MagicMock(
      status_code=200, **{"json.return_value": {"body": ROW_A_BEFORE}}
    )
    self.sleep = patch('src.time.sleep').start()
    self.issue = GitHubIssue("test/repo", "123", "token")
    self.atomic = patch.object(self.issue, "atomic_update_with_retry").start()
    self.comment = patch.object(self.issue, "comment").start()
    self.message = "Failed to reflect the Issue row for Computer1#apt (the upgrade result is not affected)"

  def try_update(self, **kwargs):
    return self.issue.try_update_row(
      computer_name="Computer1", package_manager="apt", status="success", upgraded="5", failed="0", **kwargs
    )

  def test_in_flight_failure_is_a_warning_and_does_not_raise(self):
    self.atomic.side_effect = Exception("boom")

    with self.assertLogs("src", level=logging.WARNING) as logs:
      result = self.try_update()

    self.assertFalse(result)
    self.assertEqual(self.atomic.call_count, 1)
    self.sleep.assert_not_called()
    self.assertEqual(
      [r.getMessage() for r in logs.records], ["Failed to reflect the Issue row for Computer1#apt: boom"]
    )
    self.comment.assert_not_called()

  def test_success_passes_every_argument_through(self):
    self.atomic.return_value = True

    result = self.issue.try_update_row(
      computer_name="Computer1", package_manager="apt", status="success", upgraded="5", failed="0",
      os_eol="eol", os_eol_critical=True, operation_system="os", final=True,
    )

    self.assertTrue(result)
    self.atomic.assert_called_once_with(
      computer_name="Computer1", package_manager="apt", status="success", upgraded="5", failed="0",
      os_eol="eol", os_eol_critical=True, operation_system="os",
    )

  def test_final_update_gets_one_more_attempt(self):
    self.atomic.side_effect = [Exception("boom"), True]

    with patch('src.random.uniform', return_value=1.25) as uniform:
      self.assertTrue(self.try_update(final=True))

    self.assertEqual(self.atomic.call_count, 2)
    uniform.assert_called_once_with(*self.issue.RETRY_JITTER_RANGE)
    self.sleep.assert_called_once_with(self.issue.RETRY_BASE_WAIT_SECONDS * (GitHubIssue.MAX_UPDATE_ATTEMPTS + 1) * 1.25)
    self.comment.assert_not_called()

  def test_final_retry_wait_is_randomized_within_the_jitter_range(self):
    self.atomic.side_effect = [Exception("boom"), True]
    base = self.issue.RETRY_BASE_WAIT_SECONDS * (GitHubIssue.MAX_UPDATE_ATTEMPTS + 1)
    low, high = self.issue.RETRY_JITTER_RANGE

    waits = set()
    for _ in range(20):
      self.sleep.reset_mock()
      self.atomic.side_effect = [Exception("boom"), True]
      self.try_update(final=True)
      waits.add(self.sleep.call_args.args[0])

    self.assertTrue(all(base * low <= w <= base * high for w in waits))
    self.assertGreater(len(waits), 1)

  def test_final_update_failure_is_reported_without_the_error_text(self):
    self.atomic.side_effect = Exception("boom")

    with self.assertLogs("src", level=logging.ERROR) as logs:
      result = self.try_update(final=True)

    self.assertFalse(result)
    self.assertEqual(self.atomic.call_count, 2)
    self.assertEqual([r.getMessage() for r in logs.records], [f"{self.message}: boom"])
    self.comment.assert_called_once_with(self.message)

  def test_failing_report_comment_does_not_raise(self):
    self.atomic.side_effect = Exception("boom")
    self.comment.side_effect = Exception("no comment")

    with self.assertLogs("src", level=logging.WARNING) as logs:
      result = self.try_update(final=True)

    self.assertFalse(result)
    self.assertIn("Failed to post the row update failure comment: no comment", [r.getMessage() for r in logs.records])


if __name__ == "__main__":
  unittest.main()
