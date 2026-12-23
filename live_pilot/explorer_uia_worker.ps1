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
