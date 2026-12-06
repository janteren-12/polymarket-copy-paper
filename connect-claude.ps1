# Connects the paper bot on GitHub to your Claude plan (one-time setup).
# Run it by double-clicking "Connect Claude to bot.cmd" on the Desktop.
$repo = "janteren-12/polymarket-copy-paper"
$Host.UI.RawUI.WindowTitle = "Connect Claude to the paper bot"

function Say($text, $color = "Cyan") { Write-Host ""; Write-Host $text -ForegroundColor $color }

Say "STEP 1 of 2 - A browser window will open. Log in to Claude there and click 'Authorize'."
Write-Host "            (If no browser opens, click the link that appears below.)"
Start-Sleep 2
claude setup-token

Say "STEP 2 of 2 - Copy the long code shown above (it starts with sk-ant-oat)."
Write-Host "            Select it with the mouse, then press Ctrl+C (or right-click)."
Write-Host "            This window notices it by itself - no need to paste anything."
Set-Clipboard -Value " "
$token = $null
while (-not $token) {
    Start-Sleep -Milliseconds 700
    $clip = (Get-Clipboard -Raw) -replace "\s", ""
    if ($clip -match "(sk-ant-oat[0-9A-Za-z_\-]+)") { $token = $Matches[1] }
}
Set-Clipboard -Value " "   # remove the token from the clipboard again

Say "Got it. Saving it to GitHub as a secret..." "Green"
gh secret set CLAUDE_CODE_OAUTH_TOKEN -R $repo --body $token
if ($LASTEXITCODE -ne 0) {
    Say "Saving to GitHub failed. Take a screenshot of this window and show it to Claude." "Red"
    Read-Host "Press Enter to close"; exit 1
}
$token = $null

gh workflow run paper-copy-bot -R $repo | Out-Null
Say "DONE! Claude is connected and the bot was started." "Green"
Write-Host "Dashboard: https://janteren-12.github.io/polymarket-copy-paper/"
Start-Process "https://github.com/$repo/actions"
Read-Host "`nPress Enter to close this window"
