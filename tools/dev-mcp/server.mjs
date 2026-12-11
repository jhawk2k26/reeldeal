#!/usr/bin/env node
/*
 * ReelDeal dev bridge: a tiny, dependency-free MCP server (stdio transport).
 *
 * What it gives Claude during the build:
 *   win_run / job_start(target "win")   PowerShell on THIS PC, as the logged-in user.
 *                                        Never elevated: anything that needs admin fails
 *                                        or pops a UAC prompt on your screen.
 *   ubai_run / job_start(target "ubai") bash on a Linux box through your existing `ssh ubai`
 *                                        alias (BatchMode: no password prompts, so sudo
 *                                        prompts fail instead of hanging).
 *   job_status / job_list / job_kill    watch or stop long-running work.
 *
 * Every command is appended to <project>\.devlog\commands.log so you can audit it.
 * Revoke access: delete the "reeldeal-dev" block from claude_desktop_config.json and
 * restart Claude. Nothing is installed anywhere else.
 */

import { spawn, spawnSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import { fileURLToPath } from 'node:url';

const SERVER_INFO = { name: 'reeldeal-dev', version: '1.0.0' };
const IS_WIN = process.platform === 'win32';
const HERE = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = path.resolve(process.env.DEVMCP_PROJECT_ROOT || path.join(HERE, '..', '..'));
const LOG_DIR = path.join(PROJECT_ROOT, '.devlog');
const JOB_DIR = path.join(LOG_DIR, 'jobs');
const SSH_HOST = process.env.DEVMCP_SSH_HOST || 'ubai';
const SYNC_DEFAULT_SEC = 45;
const SYNC_MAX_SEC = 170;
const MAX_RETURN_CHARS = 60000;
// Windows caps a whole command line at 32,767 chars; leave room for the exe path + flags.
const MAX_ENCODED_ARG = 30000;

fs.mkdirSync(JOB_DIR, { recursive: true });

// ---------------------------------------------------------------- helpers

function audit(line) {
  try {
    fs.appendFileSync(path.join(LOG_DIR, 'commands.log'), `[${new Date().toISOString()}] ${line}\n`);
  } catch {
    /* logging must never break a command */
  }
}

function oneLine(s, max = 500) {
  const flat = String(s).replace(/\s+/g, ' ').trim();
  return flat.length > max ? `${flat.slice(0, max)}…` : flat;
}

function capText(s) {
  if (s.length <= MAX_RETURN_CHARS) return s;
  return `…[${s.length - MAX_RETURN_CHARS} earlier chars trimmed]…\n${s.slice(-MAX_RETURN_CHARS)}`;
}

function newId() {
  return crypto.randomBytes(4).toString('hex');
}

function whereFirst(exe) {
  if (!IS_WIN) return null;
  const r = spawnSync('where.exe', [exe], { encoding: 'utf8', windowsHide: true });
  if (r.status !== 0 || !r.stdout) return null;
  return r.stdout.split(/\r?\n/).map((s) => s.trim()).find(Boolean) || null;
}

function resolvePwsh() {
  if (process.env.DEVMCP_PWSH) return process.env.DEVMCP_PWSH;
  if (!IS_WIN) return null; // off-Windows test mode runs "win" commands with bash
  const pf = process.env.ProgramFiles || 'C:\\Program Files';
  for (const c of [path.join(pf, 'PowerShell', '7', 'pwsh.exe'), path.join(pf, 'PowerShell', '7-preview', 'pwsh.exe')]) {
    if (fs.existsSync(c)) return c;
  }
  return whereFirst('pwsh.exe') || 'powershell.exe';
}

function resolveSsh() {
  if (process.env.DEVMCP_SSH) return process.env.DEVMCP_SSH;
  if (!IS_WIN) return 'ssh';
  const found = whereFirst('ssh.exe');
  if (found) return found;
  const builtin = path.join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'OpenSSH', 'ssh.exe');
  return fs.existsSync(builtin) ? builtin : 'ssh';
}

const PWSH = resolvePwsh();
const SSH = resolveSsh();

// Quiet progress bars, plain-text errors (no ANSI colour codes), UTF-8 output (wrapped:
// setting it can throw without a console). Kept on ONE line so error line numbers in your
// command are only off by one.
const PS_PRELUDE = [
  "$ProgressPreference = 'SilentlyContinue'",
  "if ($PSStyle) { $PSStyle.OutputRendering = 'PlainText' }",
  '$__rdUtf8 = New-Object System.Text.UTF8Encoding $false',
  'try { [Console]::OutputEncoding = $__rdUtf8 } catch {}',
  '$OutputEncoding = $__rdUtf8',
].join('; ');
// Report a real exit code: the native exe's code if the last command failed, 1 for a failed
// cmdlet, 0 otherwise. $? must be captured first, before anything else changes it.
const PS_POSTLUDE = '\n$__rdOk = $?\nif (-not $__rdOk) { if ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 } }';

function winSpec(command) {
  if (!PWSH) return { file: 'bash', args: ['-c', command] };
  const script = `${PS_PRELUDE}\n${command}${PS_POSTLUDE}`;
  const encoded = Buffer.from(script, 'utf16le').toString('base64');
  if (encoded.length > MAX_ENCODED_ARG) {
    return { tooLong: `Command is too long for a Windows command line (${command.length} chars). Write it to a .ps1 file in the project and run that instead.` };
  }
  const args = ['-NoLogo', '-NoProfile', '-NonInteractive'];
  if (IS_WIN) args.push('-ExecutionPolicy', 'Bypass');
  args.push('-OutputFormat', 'Text', '-EncodedCommand', encoded);
  return { file: PWSH, args };
}

// Every ubai command records its process-group id so it can be killed remotely later:
// killing the local ssh client alone does NOT stop the remote process (no tty).
function remoteWrapper(command, wrapId) {
  if (!wrapId) return command;
  return [
    `__rd_pg="$HOME/.reeldeal-dev/jobs/${wrapId}.pgid"`,
    'mkdir -p "$HOME/.reeldeal-dev/jobs"',
    'ps -o pgid= $$ | tr -d " " > "$__rd_pg"',
    'trap \'rm -f "$__rd_pg"\' EXIT',
    command,
  ].join('\n');
}

function ubaiSpec(command, wrapId) {
  const b64 = Buffer.from(remoteWrapper(command, wrapId), 'utf8').toString('base64');
  // Decode on the far side so no quoting has to survive the Windows -> ssh -> bash gauntlet.
  const remote = `bash -c "$(printf %s '${b64}' | base64 -d)"`;
  return {
    file: SSH,
    args: ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4', SSH_HOST, remote],
  };
}

function killTree(child) {
  if (!child || !child.pid || child.exitCode !== null || child.signalCode !== null) return;
  if (IS_WIN) {
    const k = spawn('taskkill', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' });
    k.on('error', () => {});
  } else {
    try {
      process.kill(-child.pid, 'SIGKILL'); // whole process group (children are spawned detached)
    } catch {
      try { child.kill('SIGKILL'); } catch { /* already gone */ }
    }
  }
}

// ---------------------------------------------------------------- running commands

const running = new Map(); // JSON-RPC request id -> { child, target, wrapId }
const cancelled = new Set(); // request ids cancelled by the client (no reply is sent for them)

function runSync({ spec, cwd, timeoutSec, rpcId, target, wrapId }) {
  return new Promise((resolve) => {
    const t0 = Date.now();
    const key = rpcId === undefined || rpcId === null ? null : String(rpcId);
    let out = '';
    let trimmed = 0;
    let timedOut = false;
    let settled = false;
    let timer = null;

    const push = (chunk) => {
      out += chunk;
      if (out.length > MAX_RETURN_CHARS * 2) {
        trimmed += out.length - MAX_RETURN_CHARS;
        out = out.slice(-MAX_RETURN_CHARS);
      }
    };
    const finish = (extra) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      if (key) running.delete(key);
      resolve({ out, trimmed, timedOut, ms: Date.now() - t0, ...extra });
    };

    let child;
    try {
      child = spawn(spec.file, spec.args, { cwd, windowsHide: true, detached: !IS_WIN, stdio: ['ignore', 'pipe', 'pipe'] });
    } catch (err) {
      finish({ spawnError: err });
      return;
    }
    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');
    child.stdout.on('data', push);
    child.stderr.on('data', push);
    if (key) running.set(key, { child, target, wrapId });
    timer = setTimeout(() => {
      timedOut = true;
      killTree(child);
      if (target === 'ubai' && wrapId) killRemote(wrapId);
    }, timeoutSec * 1000);
    child.on('error', (err) => {
      if (!child.pid) finish({ spawnError: err }); // failed to start (e.g. ENOENT)
    });
    child.on('close', (code, signal) => finish({ code, signal }));
  });
}

// Kill a remote ubai command by the process group it recorded on startup.
function killRemote(wrapId) {
  const script = [
    `f="$HOME/.reeldeal-dev/jobs/${wrapId}.pgid"`,
    '[ -f "$f" ] || exit 0',
    'pg=$(cat "$f")',
    '[ -n "$pg" ] || exit 0',
    'kill -TERM -- "-$pg" 2>/dev/null',
    'sleep 2',
    'kill -KILL -- "-$pg" 2>/dev/null',
    'rm -f "$f"',
    'exit 0',
  ].join('\n');
  return runSync({ spec: ubaiSpec(script), cwd: PROJECT_ROOT, timeoutSec: 25, rpcId: null, target: 'ubai-kill' });
}

function formatResult(r, timeoutSec, startedWhat) {
  if (r.spawnError) return { isError: true, text: `Could not start ${startedWhat}: ${r.spawnError.message}` };
  let out = r.out;
  let trimmed = r.trimmed;
  if (out.length > MAX_RETURN_CHARS) {
    trimmed += out.length - MAX_RETURN_CHARS;
    out = out.slice(-MAX_RETURN_CHARS);
  }
  const secs = (r.ms / 1000).toFixed(1);
  const head = r.timedOut
    ? `TIMED OUT after ${timeoutSec}s - process tree killed. Use job_start for long-running work.`
    : `exit code: ${r.code === null || r.code === undefined ? 'n/a' : r.code}${r.signal ? ` (signal ${r.signal})` : ''} · ${secs}s`;
  const body = (trimmed ? `…[${trimmed} chars of earlier output trimmed]…\n` : '') + (out || '(no output)');
  return { isError: Boolean(r.timedOut || r.code !== 0), text: `${head}\n${body}` };
}

// ---------------------------------------------------------------- background jobs

const jobs = new Map(); // id -> job

function startJob({ target, command, cwd, label }) {
  const id = newId();
  const logFile = path.join(JOB_DIR, `${id}.log`);
  const spec = target === 'ubai' ? ubaiSpec(command, id) : winSpec(command);
  if (spec.tooLong) return { error: spec.tooLong };
  const fd = fs.openSync(logFile, 'a');
  let fdClosed = false;
  const closeFd = () => {
    if (fdClosed) return;
    fdClosed = true;
    try { fs.closeSync(fd); } catch { /* ignore */ }
  };
  let child;
  try {
    child = spawn(spec.file, spec.args, { cwd, windowsHide: true, detached: !IS_WIN, stdio: ['ignore', fd, fd] });
  } catch (err) {
    closeFd();
    return { error: `Could not start ${spec.file}: ${err.message}` };
  }
  const job = {
    id, target, label: label || '', command, cwd, logFile,
    pid: child.pid || null, started: new Date().toISOString(),
    ended: null, code: null, signal: null, error: null, spawnFailed: false, child,
  };
  jobs.set(id, job);
  child.on('error', (err) => {
    job.error = err.message;
    if (!child.pid) {
      // Never started (e.g. ENOENT). Node still fires 'close' afterwards with a negative
      // errno as the "code" - that must not masquerade as a real exit code.
      job.spawnFailed = true;
      job.ended = job.ended || new Date().toISOString();
      closeFd();
    }
  });
  child.on('close', (code, signal) => {
    if (!job.spawnFailed) {
      job.code = code;
      job.signal = signal;
    }
    job.ended = job.ended || new Date().toISOString();
    closeFd();
    audit(`job ${id} ${job.spawnFailed ? `failed to start: ${job.error}` : `ended code=${code}${signal ? ` signal=${signal}` : ''}`}`);
  });
  return { job };
}

function tailFile(file, maxLines) {
  let st;
  try { st = fs.statSync(file); } catch { return '(no log yet)'; }
  const maxBytes = 1024 * 1024;
  const start = Math.max(0, st.size - maxBytes);
  const len = st.size - start;
  if (len === 0) return '(no output yet)';
  const buf = Buffer.alloc(len);
  const fd = fs.openSync(file, 'r');
  try { fs.readSync(fd, buf, 0, len, start); } finally { fs.closeSync(fd); }
  // \r counts as a line break so ffmpeg's progress lines show up one per line
  const lines = buf.toString('utf8').split(/\r\n|\r|\n/);
  if (start > 0) lines.shift(); // first line is probably partial
  while (lines.length && lines[lines.length - 1] === '') lines.pop();
  return capText(lines.slice(-maxLines).join('\n'));
}

function jobState(job) {
  if (job.spawnFailed) return 'failed to start';
  if (!job.ended) return 'running';
  return 'finished';
}

function describeJob(job, tailLines) {
  let s = `job ${job.id} [${job.target}]${job.label ? ` "${job.label}"` : ''}: ${jobState(job)}`;
  if (job.ended && job.code !== null) s += ` · exit code ${job.code}`;
  if (job.signal) s += ` · signal ${job.signal}`;
  if (job.error) s += ` · error: ${job.error}`;
  s += `\nstarted ${job.started}${job.ended ? ` · ended ${job.ended}` : ''}`;
  s += `\ncommand: ${oneLine(job.command, 200)}\nlog: ${job.logFile}`;
  if (tailLines > 0) s += `\n--- last ${tailLines} lines ---\n${tailFile(job.logFile, tailLines)}`;
  return s;
}

// ---------------------------------------------------------------- tools

const TOOLS = [
  {
    name: 'win_run',
    description:
      'Run PowerShell on this PC (Windows) as the logged-in user, never elevated. Returns the exit code plus combined stdout/stderr (last ~60k chars). ' +
      'Default working folder is the ReelDeal project. Anything that may take longer than ~45 s (installs, encodes, benchmarks) belongs in job_start.',
    inputSchema: {
      type: 'object',
      properties: {
        command: { type: 'string', description: 'PowerShell code. Keep it under ~10k chars; write longer scripts to a .ps1 in the project and run that.' },
        cwd: { type: 'string', description: 'Working folder: absolute, or relative to the project root. Default: project root.' },
        timeout_sec: { type: 'integer', minimum: 1, maximum: SYNC_MAX_SEC, description: `Kill the process tree after this many seconds. Default ${SYNC_DEFAULT_SEC}.` },
      },
      required: ['command'],
      additionalProperties: false,
    },
  },
  {
    name: 'ubai_run',
    description:
      'Run bash on a Linux box through the existing `ssh ubai` alias (non-interactive: sudo password prompts fail instead of hanging). ' +
      'Returns the exit code plus combined output. Anything longer than ~45 s belongs in job_start.',
    inputSchema: {
      type: 'object',
      properties: {
        command: { type: 'string', description: 'bash code to run on a Linux box.' },
        timeout_sec: { type: 'integer', minimum: 1, maximum: SYNC_MAX_SEC, description: `Kill it (locally and on a Linux box) after this many seconds. Default ${SYNC_DEFAULT_SEC}.` },
      },
      required: ['command'],
      additionalProperties: false,
    },
  },
  {
    name: 'job_start',
    description: 'Start a long-running command in the background on "win" (PowerShell on this PC) or "ubai" (bash on a Linux box). Returns a job id immediately; output goes to a log file.',
    inputSchema: {
      type: 'object',
      properties: {
        target: { type: 'string', enum: ['win', 'ubai'] },
        command: { type: 'string' },
        cwd: { type: 'string', description: 'win only: working folder (absolute, or relative to the project root). Default: project root.' },
        label: { type: 'string', description: 'Short human-readable name for the job.' },
      },
      required: ['target', 'command'],
      additionalProperties: false,
    },
  },
  {
    name: 'job_status',
    description: 'State, exit code and the last lines of output for a background job.',
    inputSchema: {
      type: 'object',
      properties: {
        job_id: { type: 'string' },
        tail_lines: { type: 'integer', minimum: 0, maximum: 2000, description: 'How many trailing log lines to include. Default 40.' },
      },
      required: ['job_id'],
      additionalProperties: false,
    },
  },
  {
    name: 'job_list',
    description: 'List background jobs started since this bridge launched.',
    inputSchema: { type: 'object', properties: {}, additionalProperties: false },
  },
  {
    name: 'job_kill',
    description: 'Stop a background job and everything it started (on ubai, the remote process group too).',
    inputSchema: {
      type: 'object',
      properties: { job_id: { type: 'string' } },
      required: ['job_id'],
      additionalProperties: false,
    },
  },
];

function requireString(v, name) {
  if (typeof v !== 'string' || !v.trim()) throw new Error(`"${name}" must be a non-empty string`);
  return v;
}

function resolveCwd(v) {
  if (v === undefined || v === null || v === '') return PROJECT_ROOT;
  if (typeof v !== 'string') throw new Error('"cwd" must be a string');
  const p = path.resolve(PROJECT_ROOT, v);
  let st;
  try { st = fs.statSync(p); } catch { throw new Error(`cwd does not exist: ${p}`); }
  if (!st.isDirectory()) throw new Error(`cwd is not a folder: ${p}`);
  return p;
}

function clampTimeout(v) {
  if (v === undefined || v === null) return SYNC_DEFAULT_SEC;
  const n = Number(v);
  if (!Number.isFinite(n)) throw new Error('"timeout_sec" must be a number');
  return Math.min(Math.max(1, Math.floor(n)), SYNC_MAX_SEC);
}

async function callTool(params, rpcId) {
  const name = params.name;
  const args = params.arguments || {};
  const result = (text, isError = false) => ({ content: [{ type: 'text', text }], isError });
  try {
    switch (name) {
      case 'win_run': {
        const command = requireString(args.command, 'command');
        const cwd = resolveCwd(args.cwd);
        const timeoutSec = clampTimeout(args.timeout_sec);
        const spec = winSpec(command);
        if (spec.tooLong) return result(spec.tooLong, true);
        audit(`win_run cwd=${cwd} timeout=${timeoutSec}s :: ${oneLine(command)}`);
        const r = await runSync({ spec, cwd, timeoutSec, rpcId, target: 'win' });
        const f = formatResult(r, timeoutSec, spec.file);
        audit(`win_run done :: ${oneLine(f.text.split('\n')[0], 200)}`);
        return result(f.text, f.isError);
      }
      case 'ubai_run': {
        const command = requireString(args.command, 'command');
        const timeoutSec = clampTimeout(args.timeout_sec);
        const wrapId = newId();
        audit(`ubai_run [${wrapId}] timeout=${timeoutSec}s :: ${oneLine(command)}`);
        const r = await runSync({ spec: ubaiSpec(command, wrapId), cwd: PROJECT_ROOT, timeoutSec, rpcId, target: 'ubai', wrapId });
        const f = formatResult(r, timeoutSec, SSH);
        audit(`ubai_run [${wrapId}] done :: ${oneLine(f.text.split('\n')[0], 200)}`);
        return result(f.text, f.isError);
      }
      case 'job_start': {
        const target = args.target;
        if (target !== 'win' && target !== 'ubai') throw new Error('"target" must be "win" or "ubai"');
        const command = requireString(args.command, 'command');
        const cwd = target === 'win' ? resolveCwd(args.cwd) : PROJECT_ROOT;
        const label = typeof args.label === 'string' ? args.label.slice(0, 80) : '';
        const { job, error } = startJob({ target, command, cwd, label });
        if (error) return result(error, true);
        audit(`job ${job.id} start [${target}] cwd=${cwd} :: ${oneLine(command)}`);
        return result(`started job ${job.id} [${target}]${label ? ` "${label}"` : ''}\nlog: ${job.logFile}\nCheck it with job_status.`);
      }
      case 'job_status': {
        const job = jobs.get(requireString(args.job_id, 'job_id'));
        if (!job) return result(`No job with id ${args.job_id} (jobs are forgotten when Claude restarts).`, true);
        const tail = args.tail_lines === undefined ? 40 : Math.max(0, Math.min(2000, Math.floor(Number(args.tail_lines)) || 0));
        return result(describeJob(job, tail));
      }
      case 'job_list': {
        if (jobs.size === 0) return result('No jobs yet.');
        return result([...jobs.values()].map((j) => describeJob(j, 0)).join('\n\n'));
      }
      case 'job_kill': {
        const job = jobs.get(requireString(args.job_id, 'job_id'));
        if (!job) return result(`No job with id ${args.job_id}.`, true);
        if (job.ended) return result(`Job ${job.id} already ended.`);
        killTree(job.child);
        if (job.target === 'ubai') await killRemote(job.id);
        audit(`job ${job.id} kill requested`);
        return result(`Kill sent to job ${job.id}. Confirm with job_status.`);
      }
      default:
        return result(`Unknown tool: ${name}`, true);
    }
  } catch (err) {
    return result(`Error: ${err && err.message ? err.message : String(err)}`, true);
  }
}

// ---------------------------------------------------------------- JSON-RPC over stdio

function send(msg) {
  process.stdout.write(`${JSON.stringify(msg)}\n`);
}

async function handle(msg) {
  if (!msg || typeof msg !== 'object') return;
  const { id, method, params } = msg;
  const isRequest = id !== undefined && id !== null && typeof method === 'string';
  try {
    switch (method) {
      case 'initialize':
        send({
          jsonrpc: '2.0',
          id,
          result: {
            protocolVersion: (params && params.protocolVersion) || '2025-06-18',
            capabilities: { tools: { listChanged: false } },
            serverInfo: SERVER_INFO,
            instructions:
              'Dev bridge for the ReelDeal project: PowerShell on this PC (win_run) and bash on a Linux box via ssh (ubai_run). ' +
              'Use job_start/job_status for anything longer than ~45 s.',
          },
        });
        return;
      case 'notifications/initialized':
        return;
      case 'ping':
        if (isRequest) send({ jsonrpc: '2.0', id, result: {} });
        return;
      case 'tools/list':
        send({ jsonrpc: '2.0', id, result: { tools: TOOLS } });
        return;
      case 'tools/call': {
        const res = await callTool(params || {}, id);
        if (cancelled.delete(String(id))) return; // client gave up on this request
        send({ jsonrpc: '2.0', id, result: res });
        return;
      }
      case 'notifications/cancelled': {
        const key = params && params.requestId !== undefined ? String(params.requestId) : null;
        const entry = key ? running.get(key) : null;
        if (entry) {
          cancelled.add(key);
          killTree(entry.child);
          if (entry.target === 'ubai' && entry.wrapId) killRemote(entry.wrapId);
          audit(`request ${key} cancelled by client`);
        }
        return;
      }
      default:
        if (isRequest) send({ jsonrpc: '2.0', id, error: { code: -32601, message: `Method not found: ${method}` } });
    }
  } catch (err) {
    if (isRequest) send({ jsonrpc: '2.0', id, error: { code: -32603, message: `Internal error: ${err && err.message ? err.message : err}` } });
  }
}

function shutdown() {
  for (const j of jobs.values()) if (!j.ended) killTree(j.child);
  process.exit(0);
}

process.stdout.on('error', () => process.exit(0)); // client went away
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  const text = line.trim();
  if (!text) return;
  let msg;
  try {
    msg = JSON.parse(text);
  } catch {
    send({ jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Parse error' } });
    return;
  }
  for (const m of Array.isArray(msg) ? msg : [msg]) handle(m);
});
rl.on('close', shutdown);

audit(`bridge started (pid ${process.pid}) · node ${process.version} · shell=${PWSH || 'bash (test mode)'} · ssh=${SSH} host=${SSH_HOST} · root=${PROJECT_ROOT}`);
