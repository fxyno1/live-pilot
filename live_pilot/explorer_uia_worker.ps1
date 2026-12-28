$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes

Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class LpWin32 {
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ScreenToClient(IntPtr hWnd, ref POINT lpPoint);
    [DllImport("user32.dll")] public static extern bool GetClientRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassNameW(IntPtr hWnd, System.Text.StringBuilder lpClassName, int nMaxCount);
    [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value);
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X; public int Y; }
    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }
}
"@
try { [void][LpWin32]::SetProcessDpiAwarenessContext([IntPtr](-4)) } catch {}

function Get-ClientSize([IntPtr]$hwnd) {
    $rc = New-Object LpWin32+RECT
    if (-not [LpWin32]::GetClientRect($hwnd, [ref]$rc)) { return $null }
    return @([int]($rc.Right - $rc.Left), [int]($rc.Bottom - $rc.Top))
}

function Get-WindowClass([IntPtr]$hwnd) {
    $sb = New-Object System.Text.StringBuilder 256
    $n = [LpWin32]::GetClassNameW($hwnd, $sb, $sb.Capacity)
    if ($n -le 0) { return '' }
    return $sb.ToString()
}

function Get-ProcessExeName([int]$procId) {
    if ($procId -le 0) { return '' }
    try {
        $p = [System.Diagnostics.Process]::GetProcessById($procId)
        $nm = [string]$p.ProcessName
        if ($nm) { return ($nm.ToLowerInvariant() + '.exe') }
    } catch {}
    return ''
}

function Verify-Binding([long]$hwndInt, [int]$expectedPid, [string]$expectedClass = '', [string]$expectedExe = '') {
    $h = [IntPtr]::new($hwndInt)
    if (-not [LpWin32]::IsWindow($h)) { return $false }
    [uint32]$actualPid = 0
    [void][LpWin32]::GetWindowThreadProcessId($h, [ref]$actualPid)
    if ($expectedPid -gt 0 -and [int]$actualPid -ne $expectedPid) { return $false }
    if ($expectedClass) {
        $actualCls = Get-WindowClass $h
        if ($actualCls -ne $expectedClass) { return $false }
    }
    if ($expectedExe) {
        $actualExe = Get-ProcessExeName ([int]$actualPid)
        if ($actualExe -and $actualExe -ne $expectedExe.ToLowerInvariant()) { return $false }
    }
    return $true
}

function Get-WritableInputCandidates([IntPtr]$hwnd) {
    $candidates = New-Object System.Collections.ArrayList
    $root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
    if ($null -eq $root) { return $candidates }
    $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::IsValuePatternAvailableProperty, $true)
    $els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
    foreach ($el in $els) {
        try {
            if ($el.Current.IsPassword) { continue }
            if ($el.Current.IsOffscreen) { continue }
            if (-not $el.Current.IsEnabled) { continue }
            # A chat composer can be unavailable while search is still editable.
            $label = ([string]$el.Current.Name) + ' ' + ([string]$el.Current.AutomationId)
            if ($label -match '(?i)搜索|查找|地址栏|网址|search|omnibox|address\s*bar|find\s*(box|in page)') { continue }
            $ct = $el.Current.ControlType
            if ($ct -eq [System.Windows.Automation.ControlType]::Edit -or $ct -eq [System.Windows.Automation.ControlType]::Document) {
                $vp = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
                if (-not $vp.Current.IsReadOnly) {
                    [void]$candidates.Add($el)
                }
            }
        } catch {}
    }
    return $candidates
}

function Get-InputControlCurrentText($el, $vp) {
    # Never infer that text is absent when the provider fails to read it.
    $curVal = $vp.Current.Value
    if ($null -eq $curVal) { throw 'uia_input_value_unknown' }
    if ($curVal.Length -gt 0) { return $curVal }
    try {
        $tp = $null
        if ($el.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$tp)) {
            $t = $tp.DocumentRange.GetText(128)
            if ($null -eq $t) { throw 'uia_input_text_unknown' }
            $t = $t.Trim("`r", "`n")
            if ($t.Length -gt 0) { return $t }
        }
    } catch { throw 'uia_input_text_unknown' }
    return ''
}

function Rect-ToClient([IntPtr]$hwnd, $rect) {
    if ($null -eq $rect -or [double]::IsInfinity($rect.Left) -or [double]::IsNaN($rect.Left)) { return $null }
    if ($rect.Width -le 0 -or $rect.Height -le 0) { return $null }
    $p1 = New-Object LpWin32+POINT
    $p1.X = [int][math]::Round($rect.Left)
    $p1.Y = [int][math]::Round($rect.Top)
    $p2 = New-Object LpWin32+POINT
    $p2.X = [int][math]::Round($rect.Right)
    $p2.Y = [int][math]::Round($rect.Bottom)
    [void][LpWin32]::ScreenToClient($hwnd, [ref]$p1)
    [void][LpWin32]::ScreenToClient($hwnd, [ref]$p2)
    return @($p1.X, $p1.Y, $p2.X, $p2.Y)
}

function Rect-ToScreen($rect) {
    if ($null -eq $rect -or [double]::IsInfinity($rect.Left) -or [double]::IsNaN($rect.Left)) { return $null }
    if ($rect.Width -le 0 -or $rect.Height -le 0) { return $null }
    return @([int][math]::Round($rect.Left), [int][math]::Round($rect.Top), [int][math]::Round($rect.Right), [int][math]::Round($rect.Bottom))
}

function Find-ShellWindow([long]$hwndInt) {
    $shell = New-Object -ComObject Shell.Application
    foreach ($w in @($shell.Windows())) {
        try {
            if ([long]$w.HWND -eq $hwndInt) { return $w }
        } catch {}
    }
    return $null
}

function Collect-UiaListItems([IntPtr]$hwnd) {
    $map = @{}
    try {
        $root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
        if ($null -eq $root) { return $map }
        $cList = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::ListItem)
        $cData = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::DataItem)
        $cond = New-Object System.Windows.Automation.OrCondition($cList, $cData)
        $els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
        foreach ($el in $els) {
            try {
                $nm = [string]$el.Current.Name
                if (-not $nm) { continue }
                $r = $el.Current.BoundingRectangle
                $sc = Rect-ToScreen $r
                $cl = Rect-ToClient $hwnd $r
                if ($null -ne $sc) {
                    $key = $nm.ToLowerInvariant()
                    if (-not $map.ContainsKey($key)) {
                        $map[$key] = @{ screen = $sc; client = $cl; el = $el }
                    }
                }
            } catch {}
        }
    } catch {}
    return $map
}

function Find-UiaElementByName([IntPtr]$hwnd, [string]$targetName, [string[]]$controlTypes) {
    $root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
    if ($null -eq $root) { return @{ status = 'not_found' } }
    $tLower = $targetName.Trim().ToLowerInvariant()
    $tStem = [System.IO.Path]::GetFileNameWithoutExtension($targetName.Trim()).ToLowerInvariant()
    $conds = @()
    foreach ($ctName in $controlTypes) {
        $ct = [System.Windows.Automation.ControlType]::$ctName
        if ($null -ne $ct) {
            $conds += New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct)
        }
    }
    if ($conds.Count -eq 0) {
        $els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
    } elseif ($conds.Count -eq 1) {
        $els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $conds[0])
    } else {
        $orCond = New-Object System.Windows.Automation.OrCondition($conds)
        $els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $orCond)
    }
    $fullMatches = New-Object System.Collections.ArrayList
    $stemMatches = New-Object System.Collections.ArrayList
    foreach ($el in $els) {
        try {
            $nm = ([string]$el.Current.Name).Trim()
            if (-not $nm) { continue }
            $nl = $nm.ToLowerInvariant()
            $ns = [System.IO.Path]::GetFileNameWithoutExtension($nm).ToLowerInvariant()
            if ($nl -eq $tLower) {
                [void]$fullMatches.Add($el)
            } elseif (($tStem -and $nl -eq $tStem) -or ($tLower -and $ns -eq $tLower)) {
                [void]$stemMatches.Add($el)
            }
        } catch {}
    }
    $exactMatches = if ($fullMatches.Count -gt 0) { $fullMatches } else { $stemMatches }
    if ($exactMatches.Count -eq 1) { return @{ status = 'ok'; el = $exactMatches[0] } }
    if ($exactMatches.Count -gt 1) { return @{ status = 'ambiguous'; count = $exactMatches.Count } }
    return @{ status = 'not_found' }
}

[Console]::Out.WriteLine('{"ready":true}')
[Console]::Out.Flush()

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $line = $line.Trim()
    if (-not $line) { continue }
    try {
        $req = $line | ConvertFrom-Json
        $cmd = [string]$req.cmd
        if ($cmd -eq 'quit') { break }
        if ($cmd -eq 'uia_focused_element_identity') {
            $foc = [System.Windows.Automation.AutomationElement]::FocusedElement
            if ($null -eq $foc) {
                $out = [ordered]@{ ok = $false; error = 'no_focused_element' }
            } else {
                $fPid = 0; $fHwnd = 0; $fRt = ''; $fCt = ''; $fAid = ''; $fCls = ''
                $fPw = $false; $fEn = $true; $fOff = $false; $fRo = $false; $fHasVp = $false
                $fBounds = $null
                $pCt = ''; $pAid = ''; $pCls = ''; $pRt = ''
                try { $fPid = [int]$foc.Current.ProcessId } catch {}
                try { $fHwnd = [int]$foc.Current.NativeWindowHandle } catch {}
                try {
                    $rtArr = $foc.GetRuntimeId()
                    if ($null -ne $rtArr -and $rtArr.Count -gt 0) { $fRt = ($rtArr -join '.') }
                } catch {}
                try { $fCt = [string]$foc.Current.ControlType.ProgrammaticName } catch {}
                try { $fAid = [string]$foc.Current.AutomationId } catch {}
                try { $fCls = [string]$foc.Current.ClassName } catch {}
                try { $fPw = [bool]$foc.Current.IsPassword } catch {}
                try { $fEn = [bool]$foc.Current.IsEnabled } catch {}
                try { $fOff = [bool]$foc.Current.IsOffscreen } catch {}
                try {
                    $r = $foc.Current.BoundingRectangle
                    if ($null -ne $r -and -not [double]::IsInfinity($r.Left) -and -not [double]::IsNaN($r.Left) -and $r.Width -gt 0 -and $r.Height -gt 0) {
                        $fBounds = @([int][math]::Round($r.Left), [int][math]::Round($r.Top), [int][math]::Round($r.Right), [int][math]::Round($r.Bottom))
                    }
                } catch {}
                $fHasTp = $false
                $fValLen = -1
                try {
                    $vpCheck = $null
                    if ($foc.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vpCheck)) {
                        $fHasVp = $true
                        try { $fRo = [bool]$vpCheck.Current.IsReadOnly } catch {}
                        try { $fValLen = ([string]$vpCheck.Current.Value).Length } catch {}
                    }
                } catch {}
                try {
                    $tpCheck = $null
                    if ($foc.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$tpCheck)) {
                        $fHasTp = $true
                        if ($fValLen -lt 0) {
                            try { $fValLen = ([string]$tpCheck.DocumentRange.GetText(512)).TrimEnd("`r", "`n").Length } catch {}
                        }
                    }
                } catch {}
                try {
                    $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
                    $par = $walker.GetParent($foc)
                    if ($null -ne $par) {
                        try { $pCt = [string]$par.Current.ControlType.ProgrammaticName } catch {}
                        try { $pAid = [string]$par.Current.AutomationId } catch {}
                        try { $pCls = [string]$par.Current.ClassName } catch {}
                        try {
                            $prt = $par.GetRuntimeId()
                            if ($null -ne $prt -and $prt.Count -gt 0) { $pRt = ($prt -join '.') }
                        } catch {}
                    }
                } catch {}
                $isEditable = ($fEn -and -not $fPw -and -not $fRo -and (($fCt -eq 'ControlType.Edit') -or (($fCt -eq 'ControlType.Document' -or $fCt -eq 'ControlType.ComboBox') -and ($fHasVp -or $fHasTp))))
                $stableId = if ($fRt) { "pid:$fPid|hwnd:$fHwnd|rt:$fRt|ct:$fCt|aid:$fAid" } else { "pid:$fPid|hwnd:$fHwnd|ct:$fCt|aid:$fAid|cls:$fCls" }
                $out = [ordered]@{
                    ok = $true
                    pid = $fPid
                    hwnd = $fHwnd
                    runtime_id = $fRt
                    control_type = $fCt
                    automation_id = $fAid
                    class_name = $fCls
                    is_password = $fPw
                    is_enabled = $fEn
                    is_offscreen = $fOff
                    is_readonly = $fRo
                    has_value_pattern = $fHasVp
                    has_text_pattern = $fHasTp
                    value_len = $fValLen
                    editable = $isEditable
                    bounds = $fBounds
                    parent_control_type = $pCt
                    parent_automation_id = $pAid
                    parent_class_name = $pCls
                    parent_runtime_id = $pRt
                    empty_aid = ([string]::IsNullOrEmpty($fAid))
                    identity = $stableId
                }
            }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
            [Console]::Out.Flush()
            continue
        }
        if ($cmd -eq 'uia_set_focused_value') {
            # Target-bound direct write onto the EXACT verified AutomationElement (never uses SendInput!).
            # Even if page JS shifts focus to another box inside an `input` event callback,
            # ValuePattern.SetValue writes ONLY to this element COM reference -> 0 chars spill to B!
            $expId = if ($null -ne $req.expected_identity) { [string]$req.expected_identity } else { '' }
            $expRt = if ($null -ne $req.expected_runtime_id) { [string]$req.expected_runtime_id } else { '' }
            $expAid = if ($null -ne $req.expected_automation_id) { [string]$req.expected_automation_id } else { '' }
            $expPid = if ($null -ne $req.expected_pid) { [int]$req.expected_pid } else { 0 }
            $val = if ($null -ne $req.value) { [string]$req.value } else { '' }
            $clearFirst = if ($null -ne $req.clear_first) { [bool]$req.clear_first } else { $false }
            $noOverwrite = if ($null -ne $req.no_overwrite) { [bool]$req.no_overwrite } else { $false }
            $foc = [System.Windows.Automation.AutomationElement]::FocusedElement
            if ($null -eq $foc) {
                $out = [ordered]@{ ok = $false; status = 'recipient_unverifiable'; error = 'no_focused_element' }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            $fPid = 0; $fHwnd = 0; $fRt = ''; $fCt = ''; $fAid = ''; $fCls = ''
            $fPw = $false; $fEn = $true; $fOff = $false
            try { $fPid = [int]$foc.Current.ProcessId } catch {}
            try { $fHwnd = [int]$foc.Current.NativeWindowHandle } catch {}
            try { $rtArr = $foc.GetRuntimeId(); if ($null -ne $rtArr -and $rtArr.Count -gt 0) { $fRt = ($rtArr -join '.') } } catch {}
            try { $fCt = [string]$foc.Current.ControlType.ProgrammaticName } catch {}
            try { $fAid = [string]$foc.Current.AutomationId } catch {}
            try { $fCls = [string]$foc.Current.ClassName } catch {}
            try { $fPw = [bool]$foc.Current.IsPassword } catch {}
            try { $fEn = [bool]$foc.Current.IsEnabled } catch {}
            try { $fOff = [bool]$foc.Current.IsOffscreen } catch {}
            $curId = if ($fRt) { "pid:$fPid|hwnd:$fHwnd|rt:$fRt|ct:$fCt|aid:$fAid" } else { "pid:$fPid|hwnd:$fHwnd|ct:$fCt|aid:$fAid|cls:$fCls" }
            if ($fPw) {
                $out = [ordered]@{ ok = $false; status = 'password_blocked'; error = 'password_field_forbidden'; identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            if ($expPid -gt 0 -and $fPid -ne $expPid) {
                $out = [ordered]@{ ok = $false; status = 'focus_changed'; error = 'pid_changed'; expected_identity = $expId; current_identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            if ($expId -and $curId -ne $expId) {
                $out = [ordered]@{ ok = $false; status = 'focus_changed'; error = 'uia_element_changed'; expected_identity = $expId; current_identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            if ($expRt -and $fRt -ne $expRt) {
                $out = [ordered]@{ ok = $false; status = 'focus_changed'; error = 'runtime_id_changed'; expected_identity = $expId; current_identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            if (-not $fEn -or $fOff) {
                $out = [ordered]@{ ok = $false; status = 'target_unavailable'; error = 'control_disabled_or_offscreen'; identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            $vp = $null
            if (-not $foc.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
                $out = [ordered]@{ ok = $false; status = 'value_pattern_unsupported'; error = 'no_value_pattern'; control_type = $fCt; identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            if ($vp.Current.IsReadOnly) {
                $out = [ordered]@{ ok = $false; status = 'readonly'; error = 'control_readonly'; identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            $existing = ''
            try { $existing = [string]$vp.Current.Value } catch {
                $out = [ordered]@{ ok = $false; status = 'recipient_unverifiable'; error = 'uia_input_value_unknown'; identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            if ($noOverwrite -and $existing.Length -gt 0) {
                $out = [ordered]@{ ok = $false; status = 'not_empty'; error = 'uia_target_not_empty'; existing_len = $existing.Length; identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            if (-not $clearFirst -and $existing.Length -gt 0) {
                $out = [ordered]@{ ok = $false; status = 'not_empty'; error = 'uia_target_not_empty'; existing_len = $existing.Length; identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            $targetVal = $val
            # Double-check focus didn't shift right before SetValue
            $foc2 = [System.Windows.Automation.AutomationElement]::FocusedElement
            $curId2 = ''
            if ($null -ne $foc2) {
                $p2=0; $h2=0; $r2=''; $c2=''; $a2=''; $cl2=''
                try { $p2 = [int]$foc2.Current.ProcessId } catch {}
                try { $h2 = [int]$foc2.Current.NativeWindowHandle } catch {}
                try { $ra2 = $foc2.GetRuntimeId(); if ($null -ne $ra2 -and $ra2.Count -gt 0) { $r2 = ($ra2 -join '.') } } catch {}
                try { $c2 = [string]$foc2.Current.ControlType.ProgrammaticName } catch {}
                try { $a2 = [string]$foc2.Current.AutomationId } catch {}
                try { $cl2 = [string]$foc2.Current.ClassName } catch {}
                $curId2 = if ($r2) { "pid:$p2|hwnd:$h2|rt:$r2|ct:$c2|aid:$a2" } else { "pid:$p2|hwnd:$h2|ct:$c2|aid:$a2|cls:$cl2" }
            }
            if ($curId2 -ne $curId) {
                $out = [ordered]@{ ok = $false; status = 'focus_changed'; error = 'uia_element_changed_before_write'; expected_identity = $curId; current_identity = $curId2 }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            try {
                $vp.SetValue($targetVal)
            } catch {
                $out = [ordered]@{ ok = $false; status = 'outcome_unknown'; outcome_unknown = $true; error = 'uia_set_value_failed'; detail = $_.Exception.Message; identity = $curId }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress)); [Console]::Out.Flush(); continue
            }
            $tpObj = $null
            $hasTpRead = $false
            try { $hasTpRead = $foc.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$tpObj) } catch {}
            $actualVal = ''
            $readErr = $false
            $verified = $false
            $matchKind = 'value_corrupted_or_unreadable'
            $hasAutoSuffix = $false
            $readChannel = 'value_pattern'
            $normTarget = ([regex]::Replace(($targetVal -replace '[\u200B-\u200F\uFEFF]', '').Trim(), '\s+', ' '))
            $normTargetUrl = (($normTarget.ToLowerInvariant() -replace '^https?://', '').TrimEnd('/'))
            # Chromium/Electron updates its UIA value cache asynchronously over renderer IPC;
            # poll up to 200ms in short steps across ValuePattern + TextPattern (never re-writes!).
            for ($poll = 0; $poll -lt 10; $poll++) {
                try {
                    $actualVal = [string]$vp.Current.Value
                    $readErr = $false
                    $readChannel = 'value_pattern'
                } catch {
                    $readErr = $true
                }
                if (($readErr -or ($actualVal.Length -eq 0 -and $targetVal.Length -gt 0)) -and $hasTpRead -and $null -ne $tpObj) {
                    try {
                        $tpText = [string]$tpObj.DocumentRange.GetText([Math]::Max(512, $targetVal.Length + 128))
                        $tpClean = $tpText.TrimEnd("`r", "`n")
                        if ($readErr -or $tpClean.Length -gt 0) {
                            $actualVal = $tpClean
                            $readErr = $false
                            $readChannel = 'text_pattern'
                        }
                    } catch {}
                }
                if (-not $readErr) {
                    if ($actualVal -ceq $targetVal) {
                        $verified = $true
                        $matchKind = 'exact_verified'
                        break
                    }
                    $normAct = ([regex]::Replace(($actualVal -replace '[\u200B-\u200F\uFEFF]', '').Trim(), '\s+', ' '))
                    if ($normTarget.Length -gt 0 -and $normAct -ceq $normTarget) {
                        $verified = $true
                        $matchKind = 'normalized_verified'
                        break
                    }
                    if ($normTarget.Length -gt 0 -and ($normTarget.Contains('.') -or $normTarget.Contains('://'))) {
                        $normActUrl = (($normAct.ToLowerInvariant() -replace '^https?://', '').TrimEnd('/'))
                        if ($normActUrl -ceq $normTargetUrl) {
                            $verified = $true
                            $matchKind = 'normalized_verified'
                            break
                        }
                    }
                    if ($normTarget.Length -gt 0 -and $normAct.Length -gt $normTarget.Length -and $normAct.ToLowerInvariant().StartsWith($normTarget.ToLowerInvariant())) {
                        $verified = $true
                        $matchKind = 'autocomplete_verified'
                        $hasAutoSuffix = $true
                        break
                    }
                }
                Start-Sleep -Milliseconds 20
            }
            if (-not $verified) {
                if (-not $readErr -and ($actualVal -ceq $existing)) {
                    $matchKind = 'no_op_unchanged'
                } else {
                    $matchKind = 'value_corrupted_or_unreadable'
                }
            }
            # Check focus IMMEDIATELY after SetValue so JS-driven focus drift (e.g. input -> B.focus()) is caught cleanly!
            $focAfter = [System.Windows.Automation.AutomationElement]::FocusedElement
            $afterId = ''
            $afterAid = ''
            $afterRt = ''
            $afterCt = ''
            $afterCls = ''
            $afterPid = 0
            $afterHwnd = 0
            $afterPw = $false
            $afterParentRt = ''
            $afterBounds = $null
            if ($null -ne $focAfter) {
                $pa=0; $ha=0; $ra=''; $ca=''; $aa=''; $cla=''
                try { $pa = [int]$focAfter.Current.ProcessId } catch {}
                try { $ha = [int]$focAfter.Current.NativeWindowHandle } catch {}
                try { $raa = $focAfter.GetRuntimeId(); if ($null -ne $raa -and $raa.Count -gt 0) { $ra = ($raa -join '.') } } catch {}
                try { $ca = [string]$focAfter.Current.ControlType.ProgrammaticName } catch {}
                try { $aa = [string]$focAfter.Current.AutomationId } catch {}
                try { $cla = [string]$focAfter.Current.ClassName } catch {}
                try { $afterPw = [bool]$focAfter.Current.IsPassword } catch {}
                try {
                    $abr = $focAfter.Current.BoundingRectangle
                    if (-not [double]::IsInfinity($abr.Left) -and -not [double]::IsNaN($abr.Left) -and $abr.Width -gt 0 -and $abr.Height -gt 0) {
                        $afterBounds = @([int]$abr.Left, [int]$abr.Top, [int]($abr.Left + $abr.Width), [int]($abr.Top + $abr.Height))
                    }
                } catch {}
                try {
                    $wA = [System.Windows.Automation.TreeWalker]::ControlViewWalker
                    $parA = $wA.GetParent($focAfter)
                    if ($null -ne $parA) {
                        $prta = $parA.GetRuntimeId()
                        if ($null -ne $prta -and $prta.Count -gt 0) { $afterParentRt = ($prta -join '.') }
                    }
                } catch {}
                $afterId = if ($ra) { "pid:$pa|hwnd:$ha|rt:$ra|ct:$ca|aid:$aa" } else { "pid:$pa|hwnd:$ha|ct:$ca|aid:$aa|cls:$cla" }
                $afterAid = $aa; $afterRt = $ra; $afterCt = $ca; $afterCls = $cla; $afterPid = $pa; $afterHwnd = $ha
            }
            $drifted = ($afterId -ne $curId)
            $isNoOp = ($matchKind -eq 'no_op_unchanged')
            $isUnknown = ($readErr -or (-not $verified -and -not $drifted -and -not $isNoOp))
            $out = [ordered]@{
                ok = ($verified -and -not $drifted)
                status = $(if ($drifted) { 'focus_changed' } elseif ($verified) { 'uia_verified' } elseif ($isNoOp) { 'no_op_unchanged' } else { 'uia_value_mismatch' })
                method = 'UIA.FocusedValuePattern'
                verified = $verified
                match_kind = $matchKind
                has_autocomplete_suffix = $hasAutoSuffix
                read_channel = $readChannel
                focus_changed = $drifted
                before_len = $existing.Length
                actual_len = $actualVal.Length
                expected_len = $targetVal.Length
                identity = $curId
                after_identity = $afterId
                after_automation_id = $afterAid
                after_runtime_id = $afterRt
                after_control_type = $afterCt
                after_class_name = $afterCls
                after_pid = $afterPid
                after_hwnd = $afterHwnd
                after_is_password = $afterPw
                after_parent_runtime_id = $afterParentRt
                after_bounds = $afterBounds
                outcome_unknown = $isUnknown
            }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
            [Console]::Out.Flush()
            continue
        }
        $hwndInt = [long]$req.hwnd
        $expectedPid = [int]$req.pid
        $expectedCls = if ($null -ne $req.expected_class) { [string]$req.expected_class } else { '' }
        $expectedExe = if ($null -ne $req.expected_exe) { [string]$req.expected_exe } else { '' }
        if (-not (Verify-Binding $hwndInt $expectedPid $expectedCls $expectedExe)) {
            $err = [ordered]@{ ok = $false; error = 'window_binding_invalid' }
            [Console]::Out.WriteLine(($err | ConvertTo-Json -Compress))
            [Console]::Out.Flush()
            continue
        }
        $hwnd = [IntPtr]::new($hwndInt)

        if ($cmd -eq 'inspect_explorer') {
            $sw = Find-ShellWindow $hwndInt
            if ($null -eq $sw) {
                $out = [ordered]@{ ok = $false; is_explorer = $false; error = 'not_explorer_shell_window' }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
                [Console]::Out.Flush()
                continue
            }
            $doc = $sw.Document
            $folderPath = [string]$doc.Folder.Self.Path
            $selSet = @{}
            foreach ($si in @($doc.SelectedItems())) {
                try { $selSet[[string]$si.Path] = $true } catch {}
            }
            $uiaMap = Collect-UiaListItems $hwnd
            $items = New-Object System.Collections.ArrayList
            foreach ($it in @($doc.Folder.Items())) {
                try {
                    $dispName = [string]$it.Name
                    $pth = [string]$it.Path
                    $isFolder = [bool]$it.IsFolder
                    $isLink = [bool]$it.IsLink
                    $nm = if (-not $isFolder -and $pth) { [System.IO.Path]::GetFileName($pth) } else { $dispName }
                    if (-not $nm) { $nm = $dispName }
                    $sz = 0
                    try { $sz = [long]$it.Size } catch {}
                    $ext = ''
                    if (-not $isFolder) { $ext = [System.IO.Path]::GetExtension($pth).ToLowerInvariant() }
                    $stem = if ($isFolder) { $nm } else { [System.IO.Path]::GetFileNameWithoutExtension($pth) }
                    $hit = $uiaMap[$nm.ToLowerInvariant()]
                    if ($null -eq $hit -and $dispName) { $hit = $uiaMap[$dispName.ToLowerInvariant()] }
                    if ($null -eq $hit -and $stem) { $hit = $uiaMap[$stem.ToLowerInvariant()] }
                    $bboxCl = if ($null -ne $hit) { $hit.client } else { $null }
                    $bboxSc = if ($null -ne $hit) { $hit.screen } else { $null }
                    [void]$items.Add([ordered]@{
                        name = $nm
                        path = $pth
                        is_folder = $isFolder
                        is_link = $isLink
                        ext = $ext
                        size_bytes = $sz
                        selected = [bool]$selSet.ContainsKey($pth)
                        bbox_client = $bboxCl
                        bbox_screen = $bboxSc
                    })
                } catch {}
            }
            $out = [ordered]@{
                ok = $true
                is_explorer = $true
                folder_path = $folderPath
                client_size = (Get-ClientSize $hwnd)
                items = $items
            }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 6 -Compress))
            [Console]::Out.Flush()
        }
        elseif ($cmd -eq 'uia_select_item') {
            $itemName = [string]$req.name
            $itemStem = [string]$req.stem
            # Prefer Explorer COM IShellFolderViewDual.SelectItem(item, 0x0D) because Win11 UIA
            # SelectionItemPattern.Select() internally calls SetFocus/SetForegroundWindow and steals focus!
            $sw = Find-ShellWindow $hwndInt
            if ($null -ne $sw) {
                $doc = $sw.Document
                $tLow = $itemName.Trim().ToLowerInvariant()
                $targetCom = $null
                foreach ($it in @($doc.Folder.Items())) {
                    try {
                        $nm = [string]$it.Name
                        $pth = [string]$it.Path
                        $fn = if (-not [bool]$it.IsFolder -and $pth) { [System.IO.Path]::GetFileName($pth) } else { $nm }
                        if ($fn.ToLowerInvariant() -eq $tLow -or $nm.ToLowerInvariant() -eq $tLow) {
                            $targetCom = $it
                            break
                        }
                    } catch {}
                }
                if ($null -ne $targetCom) {
                    $targetPath = [string]$targetCom.Path
                    # 0x01 SVSI_SELECT | 0x04 SVSI_DESELECTOTHERS | 0x08 SVSI_ENSUREVISIBLE (NO SVSI_FOCUSED)
                    $doc.SelectItem($targetCom, 0x0D)
                    $confirmed = $false
                    foreach ($si in @($doc.SelectedItems())) {
                        try {
                            if ([string]$si.Path -eq $targetPath) { $confirmed = $true; break }
                        } catch {}
                    }
                    $bc = $null
                    $bs = $null
                    $foundUia = Find-UiaElementByName $hwnd $itemName @('ListItem','DataItem','TreeItem')
                    if ($foundUia.status -eq 'not_found' -and $itemStem -and $itemStem -ne $itemName) {
                        $foundUia = Find-UiaElementByName $hwnd $itemStem @('ListItem','DataItem','TreeItem')
                    }
                    if ($foundUia.status -eq 'ok') {
                        $r = $foundUia.el.Current.BoundingRectangle
                        $bc = Rect-ToClient $hwnd $r
                        $bs = Rect-ToScreen $r
                    }
                    $out = [ordered]@{
                        ok = $confirmed
                        selected = $confirmed
                        method = 'ShellCOM.SelectItem'
                        element_name = $itemName
                        client_size = (Get-ClientSize $hwnd)
                        bbox_client = $bc
                        bbox_screen = $bs
                    }
                    if (-not $confirmed) { $out.error = 'shell_com_select_unconfirmed' }
                    [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
                    [Console]::Out.Flush()
                    continue
                }
            }
            $found = Find-UiaElementByName $hwnd $itemName @('ListItem','DataItem','TreeItem')
            if ($found.status -eq 'not_found' -and $itemStem -and $itemStem -ne $itemName) {
                $found = Find-UiaElementByName $hwnd $itemStem @('ListItem','DataItem','TreeItem')
            }
            if ($found.status -ne 'ok') {
                $out = [ordered]@{ ok = $false; error = ('uia_item_' + $found.status) }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
                [Console]::Out.Flush()
                continue
            }
            $el = $found.el
            $scrollPat = $null
            if ($el.TryGetCurrentPattern([System.Windows.Automation.ScrollItemPattern]::Pattern, [ref]$scrollPat)) {
                try { $scrollPat.ScrollIntoView() } catch {}
            }
            $selPat = $null
            if (-not $el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$selPat)) {
                $out = [ordered]@{ ok = $false; error = 'selection_item_pattern_unsupported' }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
                [Console]::Out.Flush()
                continue
            }
            $selPat.Select()
            $isSel = [bool]$selPat.Current.IsSelected
            $r = $el.Current.BoundingRectangle
            $out = [ordered]@{
                ok = $true
                selected = $isSel
                method = 'UIA.SelectionItemPattern'
                element_name = [string]$el.Current.Name
                client_size = (Get-ClientSize $hwnd)
                bbox_client = (Rect-ToClient $hwnd $r)
                bbox_screen = (Rect-ToScreen $r)
            }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
            [Console]::Out.Flush()
        }
        elseif ($cmd -eq 'uia_invoke_control') {
            $name = [string]$req.name
            $found = Find-UiaElementByName $hwnd $name @('Button','MenuItem','Hyperlink','ListItem','DataItem','TabItem','CheckBox','RadioButton','SplitButton')
            if ($found.status -ne 'ok') {
                $out = [ordered]@{ ok = $false; error = ('uia_control_' + $found.status) }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
                [Console]::Out.Flush()
                continue
            }
            $el = $found.el
            $r = $el.Current.BoundingRectangle
            $inv = $null
            $tog = $null
            $sel = $null
            $exp = $null
            $method = ''
            if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$inv)) {
                $inv.Invoke(); $method = 'Invoke'
            } elseif ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$sel)) {
                $sel.Select(); $method = 'Select'
            } elseif ($el.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$tog)) {
                $tog.Toggle(); $method = 'Toggle'
            } elseif ($el.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$exp)) {
                $stNow = $exp.Current.ExpandCollapseState
                if ($stNow -eq [System.Windows.Automation.ExpandCollapseState]::Expanded) { $exp.Collapse() } else { $exp.Expand() }
                $method = 'ExpandCollapse'
            } else {
                $out = [ordered]@{ ok = $false; error = 'uia_no_background_pattern'; bbox_client = (Rect-ToClient $hwnd $r); bbox_screen = (Rect-ToScreen $r) }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
                [Console]::Out.Flush()
                continue
            }
            $out = [ordered]@{ ok = $true; method = $method; element_name = [string]$el.Current.Name; client_size = (Get-ClientSize $hwnd); bbox_client = (Rect-ToClient $hwnd $r); bbox_screen = (Rect-ToScreen $r) }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
            [Console]::Out.Flush()
        }
        elseif ($cmd -eq 'uia_scroll') {
            $dir = [string]$req.direction
            $root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
            $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::IsScrollPatternAvailableProperty, $true)
            $els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
            $target = $null
            $bestArea = 0
            foreach ($el in $els) {
                try {
                    $sp = $el.GetCurrentPattern([System.Windows.Automation.ScrollPattern]::Pattern)
                    if (-not $sp.Current.VerticallyScrollable) { continue }
                    $r = $el.Current.BoundingRectangle
                    $area = $r.Width * $r.Height
                    if ($area -gt $bestArea) { $bestArea = $area; $target = $el }
                } catch {}
            }
            if ($null -eq $target) {
                $out = [ordered]@{ ok = $false; error = 'uia_scroll_unsupported' }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
                [Console]::Out.Flush()
                continue
            }
            $sp = $target.GetCurrentPattern([System.Windows.Automation.ScrollPattern]::Pattern)
            $amt = if ($dir -eq 'up') { [System.Windows.Automation.ScrollAmount]::SmallDecrement } else { [System.Windows.Automation.ScrollAmount]::SmallIncrement }
            $sp.Scroll([System.Windows.Automation.ScrollAmount]::NoAmount, $amt)
            $out = [ordered]@{ ok = $true; method = 'ScrollPattern'; v_pct = [math]::Round([double]$sp.Current.VerticalScrollPercent, 1) }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
            [Console]::Out.Flush()
        }
        elseif ($cmd -eq 'uia_set_value') {
            $val = [string]$req.value
            $noOverwrite = $true
            if ($null -ne $req.no_overwrite) { $noOverwrite = [bool]$req.no_overwrite }
            $candidates = @(Get-WritableInputCandidates $hwnd)
            if ($candidates.Count -ne 1) {
                $candNames = @()
                foreach ($cel in $candidates) {
                    try {
                        $cn = ([string]$cel.Current.Name).Trim()
                        if ($cn) { $candNames += $cn.Substring(0, [Math]::Min(40, $cn.Length)) }
                    } catch {}
                    if ($candNames.Count -ge 5) { break }
                }
                $out = [ordered]@{
                    ok = $false
                    error = ('uia_value_target_' + $(if ($candidates.Count -eq 0) { 'not_found' } else { 'ambiguous' }))
                    input_candidates_count = $candidates.Count
                    candidate_names = $candNames
                }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 3 -Compress))
                [Console]::Out.Flush()
                continue
            }
            $el = $candidates[0]
            $r = $el.Current.BoundingRectangle
            $bc = Rect-ToClient $hwnd $r
            $bs = Rect-ToScreen $r
            $elName = [string]$el.Current.Name
            $vp = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
            try { $existing = Get-InputControlCurrentText $el $vp } catch {
                [Console]::Out.WriteLine('{"ok":false,"error":"uia_input_value_unknown"}')
                [Console]::Out.Flush()
                continue
            }
            if ($noOverwrite -and $existing.Length -gt 0) {
                $out = [ordered]@{
                    ok = $false
                    error = 'uia_target_not_empty'
                    existing_len = $existing.Length
                    element_name = $elName
                    client_size = (Get-ClientSize $hwnd)
                    bbox_client = $bc
                    bbox_screen = $bs
                }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
                [Console]::Out.Flush()
                continue
            }
            try {
                # Pure UIA ValuePattern.SetValue: NO SetFocus, NO SetForegroundWindow, NO clipboard, NO Enter!
                $vp.SetValue($val)
            } catch {
                $out = [ordered]@{
                    ok = $false
                    error = 'uia_set_value_unknown'
                    outcome_unknown = $true
                    detail = $_.Exception.Message
                    element_name = $elName
                }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
                [Console]::Out.Flush()
                continue
            }
            $actualVal = ''
            $readErr = $false
            try { $actualVal = [string]$vp.Current.Value } catch { $readErr = $true }
            $verified = (-not $readErr) -and ($actualVal -ceq $val)
            $out = [ordered]@{
                ok = $true
                method = 'ValuePattern'
                verified = $verified
                actual_len = $actualVal.Length
                element_name = $elName
                client_size = (Get-ClientSize $hwnd)
                bbox_client = $bc
                bbox_screen = $bs
            }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
            [Console]::Out.Flush()
        }
        elseif ($cmd -eq 'explorer_navigate') {
            $dest = [string]$req.path
            $sw = Find-ShellWindow $hwndInt
            if ($null -eq $sw) {
                $out = [ordered]@{ ok = $false; error = 'not_explorer_shell_window' }
            } else {
                $sw.Navigate($dest)
                $out = [ordered]@{ ok = $true; path = $dest }
            }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
            [Console]::Out.Flush()
        }
        elseif ($cmd -eq 'uia_find_text') {
            $q = [string]$req.query
            $root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
            if ($null -eq $root -or -not $q) {
                $out = [ordered]@{ ok = $false; error = 'uia_find_text_invalid_args' }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
                [Console]::Out.Flush()
                continue
            }
            $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::IsTextPatternAvailableProperty, $true)
            $els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
            $foundRects = $null
            $matchEl = $null
            $snippet = ''
            $docLen = 0
            $fullMatches = 0
            foreach ($el in $els) {
                try {
                    $tp = $el.GetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern)
                    $doc = $tp.DocumentRange
                    $fullTxt = [string]$doc.GetText(4096)
                    $docLen = [Math]::Max($docLen, $fullTxt.Length)
                    if ($fullTxt -and -not $snippet) {
                        $snippet = $fullTxt.Substring(0, [Math]::Min(240, $fullTxt.Length))
                    }
                    $rng = $doc.FindText($q, $false, $true)
                    if ($null -ne $rng) {
                        $fullMatches += 1
                        try { $rng.ScrollIntoView($true) } catch {}
                        $rects = $rng.GetBoundingRectangles()
                        if ($null -ne $rects -and $rects.Length -gt 0) {
                            $foundRects = $rects[0]
                            $matchEl = $el
                            try {
                                $para = $rng.Clone()
                                $para.ExpandToEnclosingUnit([System.Windows.Automation.TextUnit]::Paragraph)
                                $snippet = [string]$para.GetText(300)
                                $pRects = $para.GetBoundingRectangles()
                                if ($null -ne $pRects -and $pRects.Length -gt 0) {
                                    $foundRects = $pRects[0]
                                }
                            } catch {}
                            break
                        } else {
                            $matchEl = $el
                        }
                    }
                } catch {}
            }
            if ($null -ne $matchEl) {
                $bc = if ($null -ne $foundRects) { Rect-ToClient $hwnd $foundRects } else { $null }
                $bs = if ($null -ne $foundRects) { Rect-ToScreen $foundRects } else { $null }
                $out = [ordered]@{
                    ok = $true
                    found = $true
                    method = 'UIA.TextPattern'
                    client_size = (Get-ClientSize $hwnd)
                    bbox_client = $bc
                    bbox_screen = $bs
                    doc_len = $docLen
                    snippet = $snippet
                }
            } else {
                $out = [ordered]@{
                    ok = $false
                    found = $false
                    error = 'text_not_found'
                    doc_len = $docLen
                    snippet = $snippet
                }
            }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
            [Console]::Out.Flush()
        }
        elseif ($cmd -eq 'uia_inspect_window') {
            $q = [string]$req.query
            $root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
            $hasText = $false
            $hasScroll = $false
            $hasValue = $false
            $snippet = ''
            $docTextLen = 0
            $ctrlBboxClient = $null
            $ctrlBboxScreen = $null
            $inputCandidatesCount = 0
            $uniqueInputName = ''
            $uniqueInputEmpty = $null
            $writableInputNames = @()
            $controlLabels = @()
            $hasSendButton = $false
            if ($null -ne $root) {
                try {
                    $cText = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::IsTextPatternAvailableProperty, $true)
                    $tEls = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cText)
                    if ($tEls.Count -gt 0) {
                        $hasText = $true
                        foreach ($te in $tEls) {
                            try {
                                $tp = $te.GetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern)
                                $txt = [string]$tp.DocumentRange.GetText(2048)
                                if ($txt.Length -gt $docTextLen) {
                                    $docTextLen = $txt.Length
                                    $snippet = $txt.Substring(0, [Math]::Min(320, $txt.Length))
                                }
                            } catch {}
                        }
                    }
                } catch {}
                try {
                    $cScr = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::IsScrollPatternAvailableProperty, $true)
                    $sEls = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cScr)
                    $hasScroll = ($sEls.Count -gt 0)
                } catch {}
                try {
                    $wCands = @(Get-WritableInputCandidates $hwnd)
                    $inputCandidatesCount = $wCands.Count
                    $hasValue = ($inputCandidatesCount -gt 0)
                    foreach ($wel in $wCands) {
                        try {
                            $wn = ([string]$wel.Current.Name).Trim()
                            if ($wn) { $writableInputNames += $wn.Substring(0, [Math]::Min(40, $wn.Length)) }
                        } catch {}
                        if ($writableInputNames.Count -ge 5) { break }
                    }
                    if ($inputCandidatesCount -eq 1) {
                        $w0 = $wCands[0]
                        try { $uniqueInputName = ([string]$w0.Current.Name).Trim() } catch {}
                        try {
                            $vp0 = $w0.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
                            $ex0 = Get-InputControlCurrentText $w0 $vp0
                            $uniqueInputEmpty = ($ex0.Length -eq 0)
                        } catch {}
                    }
                } catch {}
                try {
                    $cBtn = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)
                    $cTab = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::TabItem)
                    $cMnu = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::MenuItem)
                    $cOr = New-Object System.Windows.Automation.OrCondition(@($cBtn, $cTab, $cMnu))
                    $bEls = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cOr)
                    $seenLab = @{}
                    foreach ($be in $bEls) {
                        try {
                            if ($be.Current.IsOffscreen -or -not $be.Current.IsEnabled) { continue }
                            $bn = ([string]$be.Current.Name).Trim()
                            if (-not $bn) { continue }
                            $bnShort = $bn.Substring(0, [Math]::Min(36, $bn.Length))
                            $bk = $bnShort.ToLowerInvariant()
                            if ($bk -match 'send|发送') { $hasSendButton = $true }
                            if (-not $seenLab.ContainsKey($bk)) {
                                $seenLab[$bk] = $true
                                $controlLabels += $bnShort
                            }
                            if ($controlLabels.Count -ge 15) { break }
                        } catch {}
                    }
                } catch {}
                if ($q) {
                    $found = Find-UiaElementByName $hwnd $q @('Button','MenuItem','Hyperlink','ListItem','DataItem','TabItem','CheckBox','RadioButton','Edit','Text')
                    if ($found.status -eq 'ok') {
                        $r = $found.el.Current.BoundingRectangle
                        $ctrlBboxClient = Rect-ToClient $hwnd $r
                        $ctrlBboxScreen = Rect-ToScreen $r
                    }
                }
            }
            $out = [ordered]@{
                ok = $true
                client_size = (Get-ClientSize $hwnd)
                has_text_pattern = $hasText
                has_scroll_pattern = $hasScroll
                has_value_pattern = $hasValue
                doc_text_len = $docTextLen
                snippet = $snippet
                control_bbox_client = $ctrlBboxClient
                control_bbox_screen = $ctrlBboxScreen
                input_candidates_count = $inputCandidatesCount
                unique_writable_input_name = $uniqueInputName
                unique_writable_input_empty = $uniqueInputEmpty
                writable_input_names = $writableInputNames
                control_labels = $controlLabels
                has_send_button = $hasSendButton
            }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 4 -Compress))
            [Console]::Out.Flush()
        }
        else {
            $out = [ordered]@{ ok = $false; error = ('unknown_cmd:' + $cmd) }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
            [Console]::Out.Flush()
        }
    } catch {
        $errObj = [ordered]@{ ok = $false; error = $_.Exception.Message }
        [Console]::Out.WriteLine(($errObj | ConvertTo-Json -Compress))
        [Console]::Out.Flush()
    }
}
