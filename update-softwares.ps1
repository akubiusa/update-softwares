$ErrorActionPreference = "Stop"
function Test-Command {
    param (
        [string]$command
    )
    if (-not (Get-Command $command -ErrorAction SilentlyContinue)) {
        # throw, not exit: under `irm | iex` the script runs in the caller's shell, so exit would close it
        throw "Please install $command"
    }
}


Test-Command git
Test-Command python3

# Exit when $env:ISSUE_NUMBER is not defined
if (-not $env:ISSUE_NUMBER) {
    throw "ISSUE_NUMBER is not defined"
}

$userFolder = [System.Environment]::GetFolderPath('UserProfile')
$projectPath = Join-Path $userFolder "update-softwares"

New-Item -ItemType Directory -Force -Path $projectPath | Out-Null
Set-Location -Path $projectPath -ErrorAction Stop
$env:UPDATE_SOFTWARES_LOG_DIR = Join-Path $projectPath "logs"

# clone repository
if (-not (Test-Path "$projectPath\.git")) {
    git clone https://github.com/book000/update-softwares.git .
}
else {
    git pull
}

# install dependencies (native command failures are not caught by $ErrorActionPreference)
python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install requirements.txt (exit code $LASTEXITCODE)"
}

python -m src $env:ISSUE_NUMBER
