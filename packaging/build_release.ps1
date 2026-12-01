# Builds dist\Glowbo-<version>-windows-x64.zip (plus a .sha256 file):
#   Glowbo.exe                the tray app (Rust)
#   engine\                   the Python engine, frozen with PyInstaller (no Python needed)
#   THIRD-PARTY-NOTICES.txt   everything bundled, with its license
# Dependencies come from packaging\requirements-release.txt (exact versions, hashes checked)
# and tray\Cargo.lock (--locked).
# Used by .github/workflows/release.yml and runnable locally: .\packaging\build_release.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$version = (Select-String -Path "glowbo\__init__.py" -Pattern '__version__ = "(.+)"').Matches[0].Groups[1].Value
Write-Host "Building Glowbo $version"

$venv = Join-Path $root "build\venv"
if (-not (Test-Path "$venv\Scripts\python.exe")) {
    if (Get-Command py -ErrorAction SilentlyContinue) { & py -3.13 -m venv $venv } else { & python -m venv $venv }
}
$py = "$venv\Scripts\python.exe"
& $py -m pip install -q --disable-pip-version-check --require-hashes -r packaging\requirements-release.txt
if ($LASTEXITCODE) { throw "pip install failed" }

& $py tools\check_moods.py
if ($LASTEXITCODE) { throw "mood check failed" }
& $py tools\check_music_moods.py
if ($LASTEXITCODE) { throw "music mood check failed" }

& $py -m PyInstaller --noconfirm --clean --windowed --name glowbo-engine `
    --distpath build\pyi --workpath build\pyi-work --specpath build `
    --icon "$root\tray\glowbo.ico" `
    --add-data "$root\glowbo\web;glowbo\web" `
    --collect-all soundcard --collect-submodules bleak --collect-submodules winrt `
    --collect-submodules zeroconf --exclude-module openrgb `
    packaging\engine_entry.py
if ($LASTEXITCODE) { throw "PyInstaller failed" }

cargo build --release --locked --manifest-path tray\Cargo.toml
if ($LASTEXITCODE) { throw "cargo build failed" }

$out = "dist\Glowbo"
if (Test-Path dist) { Remove-Item -Recurse -Force dist }
New-Item -ItemType Directory -Force $out | Out-Null
Copy-Item "tray\target\release\glowbo-tray.exe" "$out\Glowbo.exe"
Copy-Item -Recurse "build\pyi\glowbo-engine" "$out\engine"
Copy-Item README.md, LICENSE $out
& $py packaging\notices.py "$out\THIRD-PARTY-NOTICES.txt"
if ($LASTEXITCODE) { throw "notices failed" }
$zip = "dist\Glowbo-$version-windows-x64.zip"
Compress-Archive -Path "$out\*" -DestinationPath $zip -Force
$hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
# LF, not CRLF, so `sha256sum -c` works on Linux and macOS too
Set-Content -NoNewline -Encoding ascii -Path "$zip.sha256" -Value "$hash  $(Split-Path -Leaf $zip)`n"
Write-Host "Built $zip ($([math]::Round((Get-Item $zip).Length / 1MB, 1)) MB, sha256 $hash)"
