#Requires -Version 7.0
<#
.SYNOPSIS
    Draws the Maximus app icon and writes every format Tauri needs.

.DESCRIPTION
    Generates a 1024x1024 source PNG (the same concentric-ring motif the desktop core
    renders) and feeds it to `tauri icon`, which emits icon.ico, the PNG set and the
    ICNS. Keeping the generator checked in is what makes the build reproducible: the
    icon is code, not a binary someone emailed.
#>
[CmdletBinding()]
param(
    [string]$OutDir = (Join-Path $PSScriptRoot '..\app\src-tauri\icons')
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing

$size = 1024
$bmp = [System.Drawing.Bitmap]::new($size, $size, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$g.Clear([System.Drawing.Color]::Transparent)

$cx = $size / 2
$cy = $size / 2

# --- backdrop: a dark rounded square ------------------------------------------
$rect = [System.Drawing.Rectangle]::new(0, 0, $size, $size)
$path = [System.Drawing.Drawing2D.GraphicsPath]::new()
$radius = 190
$path.AddArc($rect.X, $rect.Y, $radius, $radius, 180, 90)
$path.AddArc($rect.Right - $radius, $rect.Y, $radius, $radius, 270, 90)
$path.AddArc($rect.Right - $radius, $rect.Bottom - $radius, $radius, $radius, 0, 90)
$path.AddArc($rect.X, $rect.Bottom - $radius, $radius, $radius, 90, 90)
$path.CloseFigure()

$brush = [System.Drawing.Drawing2D.LinearGradientBrush]::new(
    $rect,
    [System.Drawing.Color]::FromArgb(255, 10, 18, 29),
    [System.Drawing.Color]::FromArgb(255, 4, 7, 12),
    [System.Drawing.Drawing2D.LinearGradientMode]::DiagonalTLBR)
$g.FillPath($brush, $path)
$brush.Dispose()

# --- core: cheap radial gradient by stacking filled circles --------------------
for ($i = 210; $i -ge 0; $i -= 6) {
    $t = $i / 210.0
    $clamp = { param($v) [int][Math]::Max(0, [Math]::Min(255, $v)) }
    $r = & $clamp (20 + (95 * (1 - $t)))
    $gr = & $clamp (70 + (185 * (1 - $t)))
    $b = & $clamp (110 + (145 * (1 - $t)))
    $a = & $clamp (60 + (140 * (1 - $t)))
    $b2 = [System.Drawing.SolidBrush]::new([System.Drawing.Color]::FromArgb($a, $r, $gr, $b))
    $g.FillEllipse($b2, [single]($cx - $i), [single]($cy - $i), [single]($i * 2), [single]($i * 2))
    $b2.Dispose()
}

# --- rings: three tilted ellipses, the holographic mount -----------------------
$rings = @(
    @{ rx = 400; ry = 400; w = 14; a = 200; dash = $false },
    @{ rx = 430; ry = 150; w = 10; a = 150; dash = $true },
    @{ rx = 150; ry = 430; w = 10; a = 120; dash = $true }
)
foreach ($ring in $rings) {
    $state = $g.Save()
    $g.TranslateTransform([single]$cx, [single]$cy)
    $g.RotateTransform(18)
    $pen = [System.Drawing.Pen]::new([System.Drawing.Color]::FromArgb($ring.a, 95, 212, 255), $ring.w)
    if ($ring.dash) {
        $pen.DashStyle = [System.Drawing.Drawing2D.DashStyle]::Custom
        $pen.DashPattern = [double[]]@(28, 18)
    }
    $g.DrawEllipse($pen, [single](-$ring.rx), [single](-$ring.ry), [single]($ring.rx * 2), [single]($ring.ry * 2))
    $pen.Dispose()
    $g.Restore($state) | Out-Null
}

# --- one amber arc, so the mark is not a single hue ----------------------------
$state = $g.Save()
$g.TranslateTransform([single]$cx, [single]$cy)
$pen = [System.Drawing.Pen]::new([System.Drawing.Color]::FromArgb(230, 255, 180, 94), 16)
$pen.StartCap = [System.Drawing.Drawing2D.LineCap]::Round
$pen.EndCap = [System.Drawing.Drawing2D.LineCap]::Round
$g.DrawArc($pen, -360, -360, 720, 720, 205, 62)
$pen.Dispose()
$g.Restore($state) | Out-Null

$g.Dispose()

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$source = Join-Path $OutDir 'source.png'
$bmp.Save($source, [System.Drawing.Imaging.ImageFormat]::Png)
$bmp.Dispose()

Write-Host "wrote $source"
Write-Host 'now run:  npx tauri icon' (Split-Path -Resolve $source)
