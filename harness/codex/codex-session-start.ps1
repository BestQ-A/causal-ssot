$ErrorActionPreference = 'Stop'

function Write-FailOpen {
    [Console]::Out.Write("{}`n")
    exit 0
}

try {
    $rawInput = ''
    if (-not [Console]::IsInputRedirected) {
        $rawInput = '{}'
    }
    else {
        $rawInput = [Console]::In.ReadToEnd()
        if ([string]::IsNullOrWhiteSpace($rawInput)) {
            $rawInput = '{}'
        }
    }

    $repoCandidates = New-Object System.Collections.Generic.List[string]
    if (-not [string]::IsNullOrWhiteSpace($env:CAUSAL_SSOT_REPO)) {
        $repoCandidates.Add($env:CAUSAL_SSOT_REPO.Trim())
    }
    foreach ($hintName in @('causal-ssot-repo-path.txt', 'repo_path.txt')) {
        $hintFile = Join-Path $PSScriptRoot $hintName
        if (Test-Path -LiteralPath $hintFile) {
            $firstLine = Get-Content -LiteralPath $hintFile -Encoding UTF8 |
                ForEach-Object { $_.Trim() } |
                Where-Object { $_ -ne '' } |
                Select-Object -First 1
            if ($firstLine) {
                $repoCandidates.Add($firstLine)
            }
        }
    }
    try {
        $fallbackRepo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..') -ErrorAction Stop).Path
        $repoCandidates.Add($fallbackRepo)
    }
    catch {
    }

    $repoRoot = ''
    foreach ($cand in $repoCandidates) {
        if ($cand -and (Test-Path -LiteralPath (Join-Path $cand 'causal_ssot\__init__.py'))) {
            $repoRoot = $cand
            break
        }
    }

    $pyCmd = $null
    $pyPrefix = ''
    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($env:CAUSAL_SSOT_PYTHON)) {
        $candidates += ,@($env:CAUSAL_SSOT_PYTHON.Trim(), '')
    }
    $candidates += ,@('python', '')
    $candidates += ,@('py', '-3 ')
    $candidates += ,@('python3', '')

    foreach ($pair in $candidates) {
        $cmdName = $pair[0]
        $prefix = $pair[1]
        $resolved = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($null -eq $resolved) {
            continue
        }
        $checkInfo = [System.Diagnostics.ProcessStartInfo]::new()
        $checkInfo.FileName = $resolved.Source
        $checkInfo.Arguments = "${prefix}-c `"import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)`""
        $checkInfo.UseShellExecute = $false
        $checkInfo.CreateNoWindow = $true
        $checkInfo.RedirectStandardOutput = $true
        $checkInfo.RedirectStandardError = $true
        $chk = [System.Diagnostics.Process]::new()
        $chk.StartInfo = $checkInfo
        try {
            if ($chk.Start() -and $chk.WaitForExit(1500) -and $chk.ExitCode -eq 0) {
                $pyCmd = $resolved.Source
                $pyPrefix = $prefix
                break
            }
        }
        catch {
        }
        finally {
            try { $chk.Dispose() } catch {}
        }
    }

    if (-not $pyCmd) {
        Write-FailOpen
    }

    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $pyCmd
    $startInfo.Arguments = "${pyPrefix}-m causal_ssot.hook_runner --harness codex"
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardInput = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $startInfo.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)

    $startInfo.Environment['PYTHONIOENCODING'] = 'utf-8'
    $startInfo.Environment['PYTHONUTF8'] = '1'
    if ($repoRoot) {
        $existingPyPath = $env:PYTHONPATH
        if ([string]::IsNullOrWhiteSpace($existingPyPath)) {
            $startInfo.Environment['PYTHONPATH'] = $repoRoot
        }
        else {
            $startInfo.Environment['PYTHONPATH'] = "$repoRoot;$existingPyPath"
        }
    }

    $proc = [System.Diagnostics.Process]::new()
    $proc.StartInfo = $startInfo
    [void]$proc.Start()

    $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
    $writer = [System.IO.StreamWriter]::new($proc.StandardInput.BaseStream, $utf8NoBom)
    $writer.Write($rawInput)
    $writer.Flush()
    $writer.Close()

    $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()
    if (-not $proc.WaitForExit(4500)) {
        try { $proc.Kill() } catch {}
        Write-FailOpen
    }
    $stdout = $stdoutTask.GetAwaiter().GetResult()
    [void]$stderrTask.GetAwaiter().GetResult()

    $trimmed = $stdout.Trim()
    if ($proc.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($trimmed)) {
        try {
            $null = $trimmed | ConvertFrom-Json -ErrorAction Stop
            [Console]::Out.Write("$trimmed`n")
            exit 0
        }
        catch {
        }
    }

    Write-FailOpen
}
catch {
    Write-FailOpen
}
