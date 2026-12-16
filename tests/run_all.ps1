# Runs the SaiHarness tests.
#   powershell -ExecutionPolicy Bypass -File tests\run_all.ps1            offline suite (no LM Studio and no window)
#   powershell -ExecutionPolicy Bypass -File tests\run_all.ps1 -Gui       + window checks on the real Qt platform
#   powershell -ExecutionPolicy Bypass -File tests\run_all.ps1 -Live      + checks against a real LM Studio (localhost:1234)
# Live tests use only models that are already LOADED and run on a temporary database; do not run them
# while something important is running in LM Studio. Tests never touch the user's database (data\saiharness.db).
param([switch]$Gui, [switch]$Live)
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root ".venv\Scripts\python.exe"
$env:PYTHONPATH = $root
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$offline = "test_richtext", "test_llm_stream", "test_context_info", "test_anthropic", "test_diag", "test_repeat_calls", "test_broken_call_history", "test_token_estimator", "test_context_guard", "test_connections",
           "test_builder_profiles", "test_profile_io", "test_backup", "test_mcp_server", "test_tools_router_agent", "test_window_tools", "test_fs_replace",
           "test_fs_replace_window", "test_fs_write", "test_shell", "test_shell_jobs", "test_ssh", "test_office_write", "test_pdf_pptx_write", "test_themes", "test_bootstrap", "test_max_steps_profile", "test_last_profile", "test_web_basics", "test_web_fetch_index", "test_web_searxng", "test_weather", "test_web_tools", "test_web_panel", "test_vision", "test_imagegen", "test_images", "test_docs", "test_memory", "test_memory_tools", "test_memory_panel", "test_permission_dialog", "test_markers", "test_agent_ca", "test_agent_enroll", "test_agent_channel", "test_agent_tools", "test_agent_identity", "test_agent_panel", "test_agent_delivery", "test_splitter", "test_delegate", "test_telegram", "test_projects", "test_time_machine", "test_compact", "test_colon_nudge", "test_loop_guard", "test_view_selector", "test_context_meter", "test_schedule", "test_browser_agent", "test_browser_shields", "test_browser", "test_computer"
$guiTests = "test_stream_scroll", "test_scroll_to_bottom", "test_render_pixels", "test_computer_host"
$liveTests = "test_connection_check_watchdog", "test_files_core", "test_files_panel_live", "test_live_chat"

$plan = @(); $offline | ForEach-Object { $plan += @{ Name = $_; Platform = "offscreen" } }
if ($Gui)  { $guiTests | ForEach-Object { $plan += @{ Name = $_; Platform = "" } } }
if ($Live) { $liveTests | ForEach-Object { $plan += @{ Name = $_; Platform = "offscreen" } } }

$failed = 0
foreach ($t in $plan) {
    $db = Join-Path $env:TEMP ("sai_" + $t.Name + ".db")
    if (Test-Path $db) { Remove-Item $db -Force -ErrorAction SilentlyContinue }
    if ($t.Platform) { $env:QT_QPA_PLATFORM = $t.Platform } else { Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue }
    $out = & $python (Join-Path $PSScriptRoot "$($t.Name).py") $db 2>&1 | Out-String
    $fails = ($out -split "`r?`n") | Where-Object { $_ -match "^FAIL" }
    if ($out -match "ALL OK" -and -not $fails) { "{0,-34} ALL OK" -f $t.Name }
    else { $failed++; "{0,-34} FAILED" -f $t.Name; $fails | ForEach-Object { "    $_" } }
}
Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
if ($failed) { "`nFailed suites: $failed"; exit 1 } else { "`nAll suites passed." }
