# Install ZCode skills from this repo into the user-scope skill directory.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1          # link (junction, no admin needed)
#   powershell -ExecutionPolicy Bypass -File .\install.ps1 -Copy    # copy files instead
#
# Default creates a directory junction at ~/.zcode/skills/<name> pointing at
# this repo's skills/<name>, so edits in the repo are picked up immediately
# (ZCode follows links when scanning skill roots). -Copy duplicates files;
# re-run after pulling repo updates.
param(
    [switch]$Copy
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $MyInvocation.MyCommand.Path
$skillsRepo = Join-Path $repo "skills"
$skillsDest = Join-Path $HOME ".zcode\skills"

if (-not (Test-Path $skillsDest)) {
    New-Item -ItemType Directory -Force $skillsDest | Out-Null
}

function Remove-SkillLinkOrDir([string]$path) {
    $item = Get-Item $path -Force
    if ($item.LinkType -eq "Junction" -or $item.LinkType -eq "SymbolicLink") {
        # Remove only the link, never the target contents.
        cmd /c "rmdir `"$path`"" | Out-Null
    } else {
        Remove-Item $path -Recurse -Force
    }
}

Get-ChildItem -Directory $skillsRepo | ForEach-Object {
    $name = $_.Name
    $src = $_.FullName
    $dst = Join-Path $skillsDest $name

    if (Test-Path $dst) {
        $item = Get-Item $dst -Force
        $isLink = $item.LinkType -eq "Junction" -or $item.LinkType -eq "SymbolicLink"
        if (-not $isLink -and -not $Copy) {
            throw "Refusing to replace a real directory at $dst. Remove it manually or pass -Copy."
        }
        Remove-SkillLinkOrDir $dst
    }

    if ($Copy) {
        Copy-Item -Recurse -Force $src $dst
        Write-Host "copied  $name -> $dst"
    } else {
        try {
            New-Item -ItemType SymbolicLink -Path $dst -Target $src -ErrorAction Stop | Out-Null
            Write-Host "linked  $name -> $src (symlink)"
        } catch {
            New-Item -ItemType Junction -Path $dst -Target $src -ErrorAction Stop | Out-Null
            Write-Host "linked  $name -> $src (junction)"
        }
    }
}

Write-Host "Done. Restart ZCode or open a new session to pick up skill changes."
