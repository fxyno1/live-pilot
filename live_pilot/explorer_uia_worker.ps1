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

function Verify-Binding([long]$hwndInt, [int]$expectedPid) {
    $h = [IntPtr]::new($hwndInt)
    if (-not [LpWin32]::IsWindow($h)) { return $false }
    [uint32]$actualPid = 0
    [void][LpWin32]::GetWindowThreadProcessId($h, [ref]$actualPid)
    if ($expectedPid -gt 0 -and [int]$actualPid -ne $expectedPid) { return $false }
    return $true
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
        if (-not (Verify-Binding $hwndInt $expectedPid)) {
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
            $root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
            $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::IsValuePatternAvailableProperty, $true)
            $els = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
            $candidates = New-Object System.Collections.ArrayList
            foreach ($el in $els) {
                try {
                    if ($el.Current.IsPassword) { continue }
                    $ct = $el.Current.ControlType
                    if ($ct -eq [System.Windows.Automation.ControlType]::Edit -or $ct -eq [System.Windows.Automation.ControlType]::Document) {
                        $vp = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
                        if (-not $vp.Current.IsReadOnly) { [void]$candidates.Add($el) }
                    }
                } catch {}
            }
            if ($candidates.Count -ne 1) {
                $out = [ordered]@{ ok = $false; error = ('uia_value_target_' + $(if ($candidates.Count -eq 0) { 'not_found' } else { 'ambiguous' })) }
                [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
                [Console]::Out.Flush()
                continue
            }
            $el = $candidates[0]
            $vp = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
            $vp.SetValue($val)
            $out = [ordered]@{ ok = $true; method = 'ValuePattern'; verified = ([string]$vp.Current.Value -eq $val); element_name = [string]$el.Current.Name }
            [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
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
                    $cVal = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::IsValuePatternAvailableProperty, $true)
                    $vEls = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cVal)
                    $hasValue = ($vEls.Count -gt 0)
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
