import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const pluginRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const rawArgs = process.argv.slice(2);

if (rawArgs.length === 0) {
  process.stderr.write("run_py.mjs: Missing Python arguments (e.g. -m causal_ssot.mcp_server).\n");
  process.exit(1);
}

function expandVars(s) {
  const rootVal = process.env.PLUGIN_ROOT || pluginRoot;
  const dataVal = process.env.PLUGIN_DATA || "";
  return s
    .replaceAll("${PLUGIN_ROOT}", () => rootVal)
    .replaceAll("${PLUGIN_DATA}", () => dataVal);
}

const forwardArgs = rawArgs.map(expandVars);

function isHookRun() {
  return forwardArgs.some(
    (arg) => arg === "causal_ssot.hook_runner" || arg.endsWith("hook_runner.py")
  );
}

function failOpenHook() {
  process.stdout.write("{}\n");
  process.exit(0);
}

function resolveRepoPath() {
  const candidates = [];

  if (process.env.CAUSAL_SSOT_REPO && process.env.CAUSAL_SSOT_REPO.trim()) {
    candidates.push(process.env.CAUSAL_SSOT_REPO.trim());
  }

  // Primary when installed directly as a self-contained AGY plugin from GitHub
  candidates.push(pluginRoot);

  const repoPathFile = path.join(pluginRoot, "repo_path.txt");
  try {
    if (fs.existsSync(repoPathFile)) {
      const content = fs.readFileSync(repoPathFile, "utf-8");
      const firstLine = content
        .split(/\r?\n/)
        .map((line) => line.trim())
        .find((line) => line.length > 0);
      if (firstLine) {
        candidates.push(firstLine);
      }
    }
  } catch {
    // Ignore unreadable repo_path.txt
  }

  for (const cand of candidates) {
    try {
      const resolved = path.resolve(cand);
      if (fs.existsSync(path.join(resolved, "causal_ssot", "__init__.py"))) {
        return resolved;
      }
    } catch {
      // Continue trying candidates
    }
  }
  return "";
}

function parsePython3Minor(dirName) {
  const match = /^Python3(\d+)/i.exec(dirName);
  return match ? Number.parseInt(match[1], 10) : -1;
}

function scanWindowsPythonInstalls() {
  const baseDirs = [];
  if (process.env.LOCALAPPDATA) {
    baseDirs.push(path.join(process.env.LOCALAPPDATA, "Programs", "Python"));
  }
  if (process.env.ProgramFiles) {
    baseDirs.push(process.env.ProgramFiles);
  }

  const found = [];
  for (const baseDir of baseDirs) {
    try {
      if (!fs.existsSync(baseDir)) continue;
      const entries = fs.readdirSync(baseDir, { withFileTypes: true });
      for (const entry of entries) {
        if (!entry.isDirectory() || !/^Python3/i.test(entry.name)) continue;
        const exePath = path.join(baseDir, entry.name, "python.exe");
        if (fs.existsSync(exePath)) {
          found.push({
            name: entry.name,
            minor: parsePython3Minor(entry.name),
            is32: /-32$/i.test(entry.name),
            exePath,
          });
        }
      }
    } catch {
      // Ignore inaccessible directories
    }
  }

  found.sort((a, b) => {
    if (b.minor !== a.minor) return b.minor - a.minor;
    if (a.is32 !== b.is32) return a.is32 ? 1 : -1;
    return b.name.localeCompare(a.name);
  });

  return found.map((item) => ({ cmd: item.exePath, prefixArgs: [] }));
}

function findPython() {
  const candidates = [];

  if (process.env.CAUSAL_SSOT_PYTHON) {
    candidates.push({ cmd: process.env.CAUSAL_SSOT_PYTHON, prefixArgs: [] });
  }

  if (process.platform === "win32") {
    candidates.push(
      { cmd: "python", prefixArgs: [] },
      { cmd: "py", prefixArgs: ["-3"] },
      { cmd: "python3", prefixArgs: [] },
      ...scanWindowsPythonInstalls()
    );
  } else {
    candidates.push(
      { cmd: "python3", prefixArgs: [] },
      { cmd: "python", prefixArgs: [] },
      { cmd: "/opt/homebrew/bin/python3", prefixArgs: [] },
      { cmd: "/usr/local/bin/python3", prefixArgs: [] },
      { cmd: "/usr/bin/python3", prefixArgs: [] }
    );
  }

  const seen = new Set();
  for (const candidate of candidates) {
    const key = `${candidate.cmd}\0${candidate.prefixArgs.join("\0")}`;
    if (seen.has(key)) continue;
    seen.add(key);

    const res = spawnSync(
      candidate.cmd,
      [
        ...candidate.prefixArgs,
        "-c",
        "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)",
      ],
      { stdio: "ignore", windowsHide: true, timeout: 4000 }
    );
    if (!res.error && res.status === 0) {
      return candidate;
    }
  }

  return null;
}

const py = findPython();
if (!py) {
  if (isHookRun()) {
    failOpenHook();
  } else {
    process.stderr.write("run_py.mjs: Python >= 3.10 interpreter not found.\n");
    process.exit(1);
  }
}

const repoPath = resolveRepoPath();
const pyPathParts = [];
if (repoPath) pyPathParts.push(repoPath);
if (process.env.PYTHONPATH) pyPathParts.push(process.env.PYTHONPATH);

const env = {
  ...process.env,
  ...(pyPathParts.length > 0 ? { PYTHONPATH: pyPathParts.join(path.delimiter) } : {}),
  PYTHONIOENCODING: "utf-8",
  PYTHONUTF8: "1",
};

const child = spawn(py.cmd, [...py.prefixArgs, ...forwardArgs], {
  stdio: "inherit",
  env,
  windowsHide: true,
});

for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, () => {
    try {
      if (!child.killed) {
        child.kill(sig);
      }
    } catch {
      // Ignore signal forwarding errors
    }
  });
}

let settled = false;

child.on("error", (err) => {
  if (settled) return;
  settled = true;
  if (isHookRun()) {
    failOpenHook();
  } else {
    process.stderr.write(`run_py.mjs: Failed to launch Python: ${err.message}\n`);
    process.exit(1);
  }
});

child.on("exit", (code) => {
  if (settled) return;
  settled = true;
  if (isHookRun() && code !== 0) {
    failOpenHook();
  } else {
    process.exit(code ?? 1);
  }
});
