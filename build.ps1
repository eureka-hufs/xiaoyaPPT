param()

$ErrorActionPreference = 'Stop'
$app = $PSScriptRoot
$icon = Join-Path $app 'assets\app.ico'
$work = Join-Path $app '.build'
$dist = Join-Path $app 'dist'

New-Item -ItemType Directory -Force -Path $work, $dist | Out-Null
try {
    $argsList = @(
        '-B', '-m', 'PyInstaller', '--noconfirm', '--clean', '--onedir', '--windowed',
        '--name', 'XiaoyaCourseDownloader', '--icon', $icon,
        '--add-data', "$icon;assets", '--paths', $app,
        '--distpath', $dist, '--workpath', (Join-Path $work 'pyinstaller'),
        '--specpath', $work, (Join-Path $app 'xiaoya_gui.py')
    )
    & python @argsList
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
    Write-Host "Built portable folder: $(Join-Path $dist 'XiaoyaCourseDownloader')"
}
finally {
    if (Test-Path -LiteralPath $work) {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}
