param(
    [Parameter(Position = 0)][string]$Package
)

# 一键导入 UDI 发布包：
#   双击运行          -> 扫 udi_inbox 目录里的所有 ZIP
#   把 ZIP 拖到 bat 上 -> 先复制进 udi_inbox，再按上面的流程导入
# 流程：备份数据库 -> 预检（不写库）-> 回车确认 -> 正式导入 -> 打印库内条数

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Pause-Exit([int]$code) {
    Read-Host "按回车关闭"
    exit $code
}

$inbox = Join-Path $root "udi_inbox"
if (-not (Test-Path -LiteralPath $inbox)) {
    New-Item -ItemType Directory -Path $inbox -Force | Out-Null
}

# 拖包进来：复制到 udi_inbox，后面统一走目录导入
if ($Package -and $Package -ne "/?") {
    if (Test-Path -LiteralPath $Package) {
        $src = (Resolve-Path -LiteralPath $Package).Path
        if ((Split-Path -Parent $src) -ne $inbox) {
            Copy-Item -LiteralPath $src -Destination $inbox -Force
            Write-Host "已复制到 udi_inbox：$(Split-Path -Leaf $src)" -ForegroundColor Green
        }
    } else {
        Write-Host "[提示] 这个路径不存在，忽略：$Package" -ForegroundColor Yellow
        Write-Host "       仍会按 udi_inbox 目录里的包继续。" -ForegroundColor Yellow
    }
}

$zips = @(Get-ChildItem -LiteralPath $inbox -File -ErrorAction SilentlyContinue |
          Where-Object { $_.Extension -ieq ".zip" })
if ($zips.Count -eq 0) {
    Write-Host "============================================================"
    Write-Host " UDI 产品库更新"
    Write-Host "============================================================"
    Write-Host "目录里还没有 ZIP：$inbox" -ForegroundColor Yellow
    Write-Host "把药监局下载的发布包（.zip）放进这个文件夹，再运行本脚本。"
    Write-Host "下载地址：https://udi.nmpa.gov.cn/download.html（每日/每周/每月/全量包）"
    Write-Host "建议：先导一次全量包补历史，之后每月导一次月度包。"
    Pause-Exit 0
}

# 优先用本机 Python 3.14（装 flask/sqlalchemy/pymysql）；PATH 里的 python 可能是别的运行时
$py = "E:\Python\Python314\python.exe"
if (-not (Test-Path -LiteralPath $py)) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $py = $cmd.Source } else {
        Write-Host "[错误] 没找到 python，请确认 Python 3.14 装在 E:\Python\Python314" -ForegroundColor Red
        Pause-Exit 1
    }
}

Write-Host "============================================================"
Write-Host " UDI 产品库更新"
Write-Host " 导入包目录：$inbox"
Write-Host " 待导入 $($zips.Count) 个 ZIP："
foreach ($z in $zips) {
    Write-Host ("   - {0}（{1:N1} MB）" -f $z.Name, ($z.Length / 1MB))
}
Write-Host "============================================================"
Write-Host ""

Write-Host "[1/3] 备份数据库（出问题可用 restore.py 回滚）..." -ForegroundColor Cyan
& $py backup.py
Write-Host ""

Write-Host "[2/3] 预检：只算这些包能命中多少条检验试剂，不写库..." -ForegroundColor Cyan
& $py udi_import.py --dry-run
Write-Host ""

$go = Read-Host "确认无误按回车开始正式导入（输入 n 取消）"
if ($go -eq "n") {
    Write-Host "已取消，未做任何写入。"
    Pause-Exit 0
}

Write-Host "[3/3] 正式导入..." -ForegroundColor Cyan
& $py udi_import.py
Write-Host ""

Write-Host "当前 UDI 产品库条数：" -NoNewline
& $py -c "import sys; sys.path.insert(0, '.'); from app import create_app; from app.models.udi import UdiProduct; app = create_app(); ctx = app.app_context(); ctx.push(); print(UdiProduct.query.count())"
Write-Host ""
Write-Host "完成。服务不用重启，页面刷新后即可扫到新产品。"
Write-Host "提示：已导入的 ZIP 可以留在 udi_inbox 里，重复导入只更新信息、不会产生重复数据。"
Pause-Exit 0
