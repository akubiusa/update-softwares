# update-softwares

Automates package updates on multiple Linux (apt) and Windows (scoop) machines, and tracks and reports the progress in a GitHub Issue.

## How it works

Each machine runs `python3 -m src <ISSUE_NUMBER>`. The tool reads the Issue body, finds the table rows that belong to the current host, and updates the rows and posts comments on the Issue while it works.

- Linux (`apt`): requires root. Repairs an interrupted dpkg (`dpkg --configure -a`) if needed, runs `apt-get update`, simulates `apt-get -s -V dist-upgrade`, comments the packages to upgrade, install and remove, runs `apt-get -y dist-upgrade`, and then **reboots the machine** (`shutdown -r 0`, 10 seconds after the final status is written). Nothing is upgraded and no reboot happens when there is nothing to do, and the machine is not rebooted when the upgrade fails.
- Windows (`scoop`): updates the buckets (`scoop update`), comments the outdated apps (`scoop status`; a failed or unrecognizable `scoop status` marks the run as failed instead of being treated as nothing to upgrade), updates apps that are not running, and asks `Do you want to update? [Y/n]` for each running app. When you accept, the app's processes are terminated, the app is updated, and it is started again. Finally it runs `scoop cleanup *` and `scoop cache rm *`. Cleanup failures are reported as a warning comment and do not affect the status.
- The OS name and version, and the OS end-of-life (EOL) date from [endoflife.date](https://endoflife.date/), are written to the row. When EOL is already past or less than 90 days away, the status mark becomes 🔴 and the EOL date is shown in bold.
- Concurrent runs on different machines are handled without a lock or a designated machine, because the whole-body `PATCH` of the Issue cannot be made conditional. Every runner merges only its own row into the latest Issue body, and before each `PATCH` it writes a record comment (`<!-- update-softwares-record -->` followed by the row line) that only that runner creates, edits in place afterwards, and skips when the row is unchanged. Any runner restores a row of another machine that differs from that machine's record. A record counts only if its first line is exactly the marker, it is at most 1 KB, it parses into one row that already exists in the body (a record never adds a row), and its author is trusted (`author_association` of `OWNER`, `MEMBER`, `COLLABORATOR` or `CONTRIBUTOR`). Invalid records are skipped with a warning, and if several comments carry the same marker the one with the latest update time (then the highest id) is used. After the write it re-reads the body and the records and confirms that this host's row is reflected (it also checks the other rows), with at most 3 attempts per update.
- Each retry waits a base time of 0.5 s multiplied by the attempt number (0.5 s, then 1.0 s) and by a random factor between 0.5 and 1.5, so machines that start at the same time do not retry in lockstep. There is no wait before the first attempt.
- The last update of a run gets one more full attempt after a wait with a base of 2.0 s (0.5 s x 4) and the same random factor, before it is declared failed.
- A row that was lost after the last update of every machine is restored by the next run of any machine.
- A failure to reflect a row is always reported separately from the tool's main result. update-softwares never lets it stop the upgrade and posts a separate "Failed to reflect the Issue row" comment. calculate-storage has no other work to protect, so its exit status 1 is the failure signal. Here, in-flight updates that fail are only logged as warnings, and a final update that still fails is also logged as an error, while the upgrade result and, on Linux, the reboot decision stay as they were.

## Requirements

- Python 3 with the packages in `requirements.txt` (`requests`, `psutil`). CI runs the tests on Python 3.10 to 3.13 on Windows.
- A GitHub token that can read and edit the Issue and post comments on it, saved in `data/github_token.txt` (relative to the directory you run the tool from).
- Linux: root privileges and `apt-get`.
- Windows: [scoop](https://scoop.sh/) and the `SCOOP` environment variable (set by the scoop installer). The tool must be run in an interactive console because it prompts for running apps.

### Issue format

The Issue body must contain a Markdown table with one row per machine and package manager. Each row ends with an HTML comment that identifies the host and the package manager. `<hostname>` is the host name the tool sees (`COMPUTERNAME` on Windows, the node name from `uname` on Linux), and `<package_manager>` is `apt` or `scoop`.

```markdown
| Status | Computer | OS | Package manager | Upgraded | Failed | OS EOL |
| --- | --- | --- | --- | --- | --- | --- |
| ⏳ | pc01 | Ubuntu 24.04 LTS | apt | 0 | 0 | - | <!-- update-softwares#pc01#apt -->
```

Rows with 6 or 7 cells are supported (the 7th cell, OS EOL, is optional); rows with other cell counts or escaped pipes are ignored and preserved unchanged. Status marks are ✅ (success), ⏳ (running) and 🔴 (failed or EOL critical). Hosts that have no row are skipped with a warning.

## Usage

```bash
pip install -r requirements.txt
python3 -m src <ISSUE_NUMBER>
```

The Issue is looked up in `book000/book000` by default. Set `GITHUB_REPOSITORY` (`owner/repo`) to use another repository.

### Environment variables

| Variable | Description |
| --- | --- |
| `GITHUB_REPOSITORY` | Repository that holds the Issue (`owner/repo`). Default: `book000/book000`. |
| `UPDATE_SOFTWARES_LOG_DIR` | Log directory. Default: `/opt/update-softwares/logs` on Linux, `%USERPROFILE%\update-softwares\logs` on Windows. |
| `SCOOP` | scoop installation directory (Windows). Set by the scoop installer. |
| `ISSUE_NUMBER` | Issue number. Only read by the wrapper scripts below. |
| `UPDATE_SOFTWARES_WINGET_DRY_RUN` | Set to `1` to only list the winget packages that would be upgraded (Windows). See "Upgrading selected packages automatically". |

A log file `YYYY-MM-DD.log` is written to the log directory (DEBUG level). INFO and above are also printed to the console.

### Wrapper scripts

Both scripts need `ISSUE_NUMBER` to be set, clone or update this repository on each run, set `UPDATE_SOFTWARES_LOG_DIR`, and then run `python -m src`.

- `update-softwares.sh` (Linux, run as root): clones into `/opt/update-softwares`, offers to install `git` and `python3`, installs `python3-venv` with apt when `ensurepip` is unavailable, creates a virtual environment (recreated with `python3 -m venv --clear venv` when its pip does not run), installs `requirements.txt`, and runs the tool.
- `update-softwares.ps1` (Windows): clones into `%USERPROFILE%\update-softwares`, installs `requirements.txt` with `python -m pip`, and runs the tool with `python`.

## Windows: winget apps

After the scoop update, the tool prints the apps managed by winget that are outdated to the console and the log. **It only updates the packages you list in the allowlist below.** Update the others manually.

Outdated apps are shown in two sections.

- auto-updatable: can be updated with `winget upgrade`
- manual: outdated but not eligible for `winget upgrade` (for example when the installer type changed; a reinstall may be required)

The names and versions of these outdated apps are not posted to the Issue, because the Issue may be in a public repository.

### Upgrading selected packages automatically

The tool upgrades a winget package only when its ID is listed in `data/winget_auto_update.txt` (next to `data/github_token.txt`; `data/` is git-ignored, so each machine keeps its own list).

- One package ID per line, for example `CubeSoft.CubePDF`. Lines starting with `#` are comments, blank lines are ignored, and IDs are matched case-insensitively.
- Each ID is a separate target: `CubeSoft.CubePDFUtility` has to be listed on its own.
- Without the file, or with an empty one, nothing is upgraded and the behavior is unchanged.

The upgrade runs after the scoop update and its Issue row, so it never changes the scoop row or counts.

1. Pinned packages (`winget pin list`) are never upgraded, even when listed. If the pin list cannot be read, nothing is upgraded.
2. Listed packages that are in the manual section are skipped.
3. The remaining listed packages are upgraded one at a time with `winget upgrade --id <ID> -e --source winget --silent --accept-source-agreements --accept-package-agreements --disable-interactivity`, with no prompt and a 10 minute timeout per package. `--all` is never used.
4. The outdated list is read again afterwards: a package that is still outdated counts as failed even when winget exited with code 0. A failure does not stop the other packages and is not retried; the package is a target again on the next run.

The results are posted to the Issue as a `## <computer name> : winget upgrade` comment with the columns Name, ID, Installed Version, Latest Version and Result (`updated`, `failed`, `failed (could not verify)` or `skipped (<reason>)`). Only the listed packages appear in it. A package that is listed and pinned is reported as `skipped (pinned)`.

Set the environment variable `UPDATE_SOFTWARES_WINGET_DRY_RUN=1` to only list the targets and the skipped packages: nothing is upgraded and nothing is posted.

### Requirements

Both are required for the report and for the automatic upgrade (which also needs the `winget` command). When either is missing, the tool logs a warning and skips the report and the upgrade; the scoop / apt update and the Issue result are not affected. Neither is installed automatically.

1. PowerShell 7 (`pwsh`)

   ```powershell
   winget install --id Microsoft.PowerShell --source winget
   ```

2. The `Microsoft.WinGet.Client` module (installed in PowerShell 7)

   ```powershell
   Install-Module -Name Microsoft.WinGet.Client -Repository PSGallery -Scope CurrentUser
   ```

### Excluding apps

Pin an app with `winget pin` to stop it from being reported or upgraded by this tool.

```powershell
winget pin add --id <package ID>
```

List the pins with `winget pin list`.

## Development

```bash
pip install -r requirements.txt pytest
pytest tests/
```

The same tests also run with `python3 -m unittest discover -s tests -p "test_*.py"`.
