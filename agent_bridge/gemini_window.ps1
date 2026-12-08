# Windows PowerShell 5.1. Keep the source ASCII and stdout UTF-8.
param([Parameter(Mandatory=$true)][ValidateSet('catalog','read')][string]$Mode)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$maxText = 1000000
$maxTurns = 512

function Stop-Read([string]$Code) {
    throw (New-Object System.InvalidOperationException("bridge:$Code"))
}

function Get-DocumentIdentity($Document) {
    $url = $Document.GetCurrentPropertyValue([System.Windows.Automation.ValuePattern]::ValueProperty)
    if ($url -isnot [string] -or $url -cnotmatch '^https://gemini\.google\.com/(?:u/\d+/)?app/([a-f0-9]{1,64})/?(?:[?#].*)?\z') { return }
    $session = $Matches[1]
    $name = $Document.Current.Name
    if ($name -notmatch '^(.*?)\s+[-\u2013\u2014]\s+(?:Google\s+)?Gemini\s*\z') { return }
    $title = $Matches[1].Trim()
    if ($title) { return @{title=$title; session_id=$session} }
}

function Get-ByType($Root, $Type) {
    $condition = New-Object System.Windows.Automation.PropertyCondition($ae::ControlTypeProperty,$Type)
    $cache.Push()
    try { $elements = $Root.FindAll('Descendants', $condition) }
    finally { $cache.Pop() }
    return $elements
}

function Get-ClassMatches($Elements, [string]$Class) {
    $pattern = '(?:^|\s)' + [regex]::Escape($Class) + '(?:\s|$)'
    foreach ($element in $Elements) {
        if ($element.Cached.ClassName -cmatch $pattern) { $element }
    }
}

function Read-Range($Range, [int]$Remaining) {
    $text = $Range.GetText($Remaining + 1)
    if ($text.Length -gt $Remaining) { Stop-Read 'read_limit_exceeded' }
    return $text
}

function Get-ResponseText($Panel, $Pattern, [int]$Remaining) {
    $cursor = $Pattern.RangeFromChild($Panel)
    $builder = New-Object System.Text.StringBuilder
    # Exclude code-block toolbar buttons by their ranges. All other text keeps
    # its original order, whitespace, inline boundaries and code line breaks.
    foreach ($button in (Get-ByType $Panel $ct::Button)) {
        $range = $Pattern.RangeFromChild($button)
        # Chromium exposes popovers whose text extends beyond the panel. Only
        # subtract a fully contained button; never trim chat text on a guess.
        if ($cursor.CompareEndpoints('Start',$range,'Start') -gt 0 -or
            $cursor.CompareEndpoints('End',$range,'End') -lt 0) { continue }
        $before = $cursor.Clone()
        $before.MoveEndpointByRange('End',$range,'Start')
        [void]$builder.Append((Read-Range $before ($Remaining - $builder.Length)))
        $cursor.MoveEndpointByRange('Start',$range,'End')
    }
    [void]$builder.Append((Read-Range $cursor ($Remaining - $builder.Length)))
    return $builder.ToString()
}

function Read-Conversation($Document) {
    $groups = @(Get-ByType $Document $ct::Group)
    $history = @(Get-ClassMatches $groups 'chat-history')
    if ($history.Count -ne 1) { Stop-Read 'unsupported_layout' }
    $pattern = $Document.GetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern)
    $messages = New-Object 'System.Collections.Generic.List[object]'
    $remaining = $maxText
    $lastRole = ''
    foreach ($group in (Get-ByType $history[0] $ct::Group)) {
        $classes = $group.Cached.ClassName -split '\s+'
        if ($classes -ccontains 'query-content') {
            $role = 'user'
            $labels = @(Get-ClassMatches (Get-ByType $group $ct::Text) 'screen-reader-user-query-label')
            if ($labels.Count -ne 1) { Stop-Read 'unsupported_layout' }
            $label = Read-Range ($pattern.RangeFromChild($labels[0])) ($remaining + 32)
            # The accessible heading includes a localized speaker prefix.
            $prefix = '^(?:You said|[\u4f60\u60a8][\u8bf4\u8aaa])(?:\s+|[:\uff1a]\s*)'
            if ($label -notmatch $prefix) { Stop-Read 'unsupported_user_label' }
            $text = $label.Substring($Matches[0].Length)
        }
        elseif ($classes -ccontains 'presented-response-container') {
            $role = 'assistant'
            $panels = @(Get-ClassMatches (Get-ByType $group $ct::Group) 'markdown-main-panel')
            if ($panels.Count -ne 1) { Stop-Read 'unsupported_layout' }
            $text = Get-ResponseText $panels[0] $pattern $remaining
        }
        else { continue }

        if ($lastRole -eq $role -or [string]::IsNullOrWhiteSpace($text)) { Stop-Read 'unsupported_layout' }
        $remaining -= $text.Length
        if ($remaining -lt 0 -or $messages.Count -ge $maxTurns) { Stop-Read 'read_limit_exceeded' }
        $messages.Add(@{role=$role; text=$text})
        $lastRole = $role
    }
    if ($messages.Count -eq 0) { Stop-Read 'unsupported_layout' }
    return $messages
}

function Invoke-Reader {
    $target = $env:BRIDGE_GEMINI_SESSION
    if ($Mode -eq 'read' -and $target -cnotmatch '^[a-f0-9]{1,64}\z') { Stop-Read 'invalid_session' }
    $chats = New-Object 'System.Collections.Generic.List[object]'
    $pids = @((Get-Process -Name Gemini -ErrorAction SilentlyContinue) | ForEach-Object { $_.Id })
    if ($pids.Count) {
        Add-Type -AssemblyName UIAutomationTypes, UIAutomationClient
        $ae = [System.Windows.Automation.AutomationElement]
        $ct = [System.Windows.Automation.ControlType]
        $cache = New-Object System.Windows.Automation.CacheRequest
        $cache.Add($ae::ClassNameProperty)
        $wins = $ae::RootElement.FindAll('Children',[System.Windows.Automation.Condition]::TrueCondition)
        if ($wins.Count -eq 0) { Stop-Read 'desktop_unavailable' }
        $seen = @{}
        foreach ($win in $wins) {
            if ($pids -notcontains $win.Current.ProcessId) { continue }
            foreach ($doc in (Get-ByType $win $ct::Document)) {
                $identity = Get-DocumentIdentity $doc
                if (!$identity) { continue }
                if ($Mode -eq 'read' -and $identity.session_id -ceq $target) {
                    $messages = @(Read-Conversation $doc)
                    $check = Get-DocumentIdentity $doc
                    if (!$check -or $check.session_id -cne $target -or $check.title -cne $identity.title) {
                        Stop-Read 'session_changed'
                    }
                    return @{title=$identity.title; session_id=$target; messages=$messages}
                }
                if (!$seen.ContainsKey($identity.session_id)) {
                    $seen[$identity.session_id] = $true
                    $chats.Add($identity)
                }
            }
        }
    }
    if ($Mode -eq 'read') { Stop-Read 'session_not_open' }
    return @{chats=$chats}
}

try {
    $result = Invoke-Reader
    [Console]::WriteLine((ConvertTo-Json -InputObject $result -Depth 5 -Compress))
}
catch {
    $code = 'desktop_read_failed'
    if ($_.Exception.Message -match '^bridge:([a-z_]+)$') { $code = $Matches[1] }
    [Console]::WriteLine((ConvertTo-Json -InputObject @{error=$code} -Compress))
    exit 1
}
