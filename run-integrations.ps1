# 使用独立增量依赖环境启动，不改变系统 Python 的包。
$integrationPython = Join-Path $PSScriptRoot '.venv-integrations\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $integrationPython)) {
    throw '请先创建 .venv-integrations 并安装 requirements-integrations.txt，详见 README.md。'
}
Push-Location -LiteralPath $PSScriptRoot
try {
    & $integrationPython (Join-Path $PSScriptRoot 'run.py') @args
} finally {
    Pop-Location
}
