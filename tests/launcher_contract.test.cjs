// Structural launch-contract coverage. Native CMD/PowerShell execution requires Windows.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const root = path.resolve(__dirname, "..");
const batch = fs.readFileSync(path.join(root, "run.bat"), "utf8");
const powershell = fs.readFileSync(path.join(root, "run.ps1"), "utf8");

test("batch launch delegates to the authenticated PowerShell entry point", () => {
  assert.match(batch, /powershell\.exe[^\r\n]*-File "%~dp0run\.ps1"/i);
  assert.doesNotMatch(batch, /uvicorn|tauri dev|taskkill|netstat/i);
  assert.match(batch, /set "RESULT=%ERRORLEVEL%"/);
  assert.match(batch, /exit \/b %RESULT%/);
});

test("batch setup-check flag maps to a PowerShell switch without launching the app", () => {
  assert.match(batch, /if \/i "%~1"=="--check"/);
  assert.match(batch, /-File "%~dp0run\.ps1" -Check/);
  assert.match(powershell, /^param\(\[switch\]\$Check\)/);
  const check = powershell.indexOf("if ($Check)");
  const backendStart = powershell.indexOf("# 4) Start the speech backend");
  assert.ok(check > 0 && check < backendStart);
  assert.match(powershell.slice(check, backendStart), /exit 0/);
});

test("one private key is loaded before backend and desktop startup", () => {
  const key = powershell.indexOf("$env:PEKKA_CONTROL_TOKEN =");
  const backend = powershell.indexOf("Start-Process -FilePath $venvPython");
  const authenticate = powershell.indexOf("# Verify the inherited key");
  const desktop = powershell.indexOf("npm.cmd exec -- tauri dev");
  assert.ok(key > 0 && key < backend);
  assert.ok(backend < authenticate && authenticate < desktop);
  assert.match(powershell, /-Headers \$controlHeaders/);
  assert.doesNotMatch(powershell, /Stop-Process|taskkill/i);
});

test("shared launcher preserves optional Ollama fallback before starting the speech backend", () => {
  const ollama = powershell.slice(powershell.indexOf("# 3) Ensure"), powershell.indexOf("if ($Check)"));
  assert.match(ollama, /try\s*\{/);
  assert.match(ollama, /catch\s*\{\s*Write-Warning "Optional Ollama setup failed/);
  const fallback = ollama.slice(ollama.indexOf('Write-Warning "Optional Ollama setup failed'));
  assert.doesNotMatch(fallback, /\bthrow\b|\bexit\b/);
});

test("private key setup changes only access rules without owner or audit privileges", () => {
  const setup = powershell.slice(0, powershell.indexOf("$controlHeaders ="));
  assert.match(setup, /GetAccessControl\(\$keyDirectory, \[System\.Security\.AccessControl\.AccessControlSections\]::Access\)/);
  assert.match(setup, /RemoveAccessRuleSpecific\(\$existingRule\)/);
  assert.match(setup, /\[System\.IO\.Directory\]::SetAccessControl\(\$keyDirectory, \$acl\)/);
  assert.doesNotMatch(setup, /Set-Acl|\.SetOwner\(|AccessControlSections\]::(?:Audit|All)/);
});
