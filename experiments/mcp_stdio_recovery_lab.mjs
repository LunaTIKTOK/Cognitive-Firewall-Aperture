import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { existsSync, lstatSync, readFileSync, readdirSync, writeSync } from 'node:fs';
import { createRequire } from 'node:module';
import { basename, delimiter, dirname, isAbsolute, join, sep } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const SELF = fileURLToPath(import.meta.url);
const [mode, root, source, python, dependencies, consumer, phase] = process.argv.slice(2);
const SERVER = mode === 'server';
const K = 'synthetic-work-01';
const TEXT = 'Synthetic durable draft';
const OWNER = 'owner';
const LOST = 73;
const TIMEOUT = 90_000;
const TOOL = 'synthetic_delivery';
const sha = s => createHash('sha256').update(s, 'utf8').digest('hex');
const json = JSON.stringify;

const cases = [
  ['lost',    { operation: 'start',  key: K, text: TEXT }, 'CONNECTION_CLOSED'],
  ['exact',   { operation: 'retry',  key: K, text: TEXT }, 'ACKED'],
  ['changed', { operation: 'retry',  key: K, text: TEXT + '!' }, 'BINDING_MISMATCH'],
  ['lookup',  { operation: 'lookup', key: K }, 'ACKED'],
  ['unknown', { operation: 'lookup', key: 'synthetic-work-02' }, 'UNKNOWN_KEY'],
  ['wrong',   { operation: 'lookup', key: K, principal: 'other' }, 'UNAUTHORIZED']
];

const report = {
  scope: 'offline-local-synthetic-only',
  retention_24h: 'UNPROVEN',
  bypass_resistance: 'UNPROVEN',
  tests: []
};

const bootstrap = String.raw`
import json,runpy,sys,time
from pathlib import Path
roots,source,root,action,*args=sys.argv[1:]
sys.path[:0]=json.loads(roots)
if action=="worker":
    sys.argv=[source,"--root",root,"--worker",*args]
    runpy.run_path(source,run_name="__main__")
else:
    m=runpy.run_path(source,run_name="_published_lab")
    root=m["rootpath"](Path(root))
    need=m["need"]
    if action=="init":
        root.mkdir(mode=0o700,exist_ok=False)
        m["write"](root/"pack.json",m["PACK"])
        m["write"](root/"manifest.json",m["fixture"](int(time.time())+3*m["DAY"]))
        (root/"plant").mkdir(mode=0o700)
        out={"initialized":True}
    elif action=="observe":
        need(root.is_dir())
        out=m["observe"](root)
    elif action=="sender":
        folder=m["safe"](root/"plant")
        need(folder.is_dir())
        sender=m["read"](folder/"sender.json")
        start=m["read"](root/"initial-start.json")
        need(m["ack"](sender))
        need(start["attempt"]==args[0])
        out={"attempt":start["attempt"],"sha256":m["sha"](sender["receipt"])}
    else:
        raise ValueError("invalid bootstrap action")
    print(m["enc"](out),flush=True)
`;

let roots, env, Client, StdioClientTransport, McpServer, StdioServerTransport;
let fromJsonSchema, core;

function validate() {
  assert.ok(mode === 'test' || SERVER, 'expected test mode');
  assert.equal(process.argv.length, SERVER ? 9 : 8, 'invalid argument count');

  for (const p of [root, source, python, consumer]) {
    assert.ok(isAbsolute(p) && !p.split(sep).includes('..'), 'absolute paths required');
  }

  assert.equal(basename(source), 'lost_response_contract_lab.py');
  assert.equal(basename(consumer), 'package.json');
  assert.equal(basename(dirname(consumer)), 'consumer-final');

  for (const p of [source, python, consumer]) {
    assert.ok(lstatSync(p).isFile(), 'expected regular file');
  }

  roots = dependencies.split(delimiter);
  assert.ok(roots.length && roots.every(p =>
    p && isAbsolute(p) && lstatSync(p).isDirectory()
  ), 'invalid dependency roots');

  if (SERVER) {
    assert.ok(cases.some(([name]) => name === phase));
    assert.ok(lstatSync(root).isDirectory());
  } else {
    assert.ok(!existsSync(root), 'fresh root required');
  }

  env = Object.create(null);
  for (const k of [
    'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
    'TEMP', 'TMP', 'TMPDIR', 'SQLITE_TMPDIR',
    'XDG_CACHE_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME'
  ]) env[k] = root;

  env.PATH = dirname(python);

  if (process.platform === 'win32') {
    const w = process.env.SystemRoot;
    assert.ok(w && isAbsolute(w) && !w.includes(';'));
    env.SystemRoot = env.WINDIR = w;
    env.PATH += delimiter + join(w, 'System32');
  }

  for (const k of Object.keys(process.env)) delete process.env[k];
  Object.assign(process.env, env);
}

async function sdk() {
  const require = createRequire(consumer);
  const load = name => import(pathToFileURL(require.resolve(name)).href);

  for (const name of ['client', 'server', 'core']) {
    const pkg = `@modelcontextprotocol/${name}`;
    let dir = dirname(require.resolve(pkg));

    for (;;) {
      const file = join(dir, 'package.json');
      if (existsSync(file)) {
        const manifest = JSON.parse(readFileSync(file, 'utf8'));
        if (manifest.name === pkg) {
          assert.equal(manifest.version, '2.6.0', `unexpected ${pkg} version`);
          break;
        }
      }
      assert.notEqual(dirname(dir), dir, `missing ${pkg} manifest`);
      dir = dirname(dir);
    }
  }

  const [client, clientIO, server, serverIO, shared] = await Promise.all([
    load('@modelcontextprotocol/client'),
    load('@modelcontextprotocol/client/stdio'),
    load('@modelcontextprotocol/server'),
    load('@modelcontextprotocol/server/stdio'),
    load('@modelcontextprotocol/core')
  ]);

  ({ Client } = client);
  ({ StdioClientTransport } = clientIO);
  ({ McpServer, fromJsonSchema } = server);
  ({ StdioServerTransport } = serverIO);
  core = shared;

  for (const fn of [
    Client, StdioClientTransport, McpServer, StdioServerTransport, fromJsonSchema
  ]) assert.equal(typeof fn, 'function', 'missing SDK export');
}

function py(action, ...args) {
  assert.ok(['init', 'observe', 'sender', 'worker'].includes(action));

  const p = spawnSync(python, [
    '-I', '-B', '-X', 'utf8', '-c', bootstrap,
    json(roots), source, root, action, ...args
  ], {
    cwd: action === 'init' ? dirname(root) : root,
    env,
    shell: false,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
    encoding: 'utf8',
    timeout: TIMEOUT,
    killSignal: 'SIGKILL',
    maxBuffer: 1024 * 1024
  });

  assert.ok(!p.error && p.signal === null, `Python ${action} failed`);
  assert.ok(Number.isInteger(p.status));

  if (action === 'worker') return p;

  assert.equal(p.status, 0, `Python ${action} exited ${p.status}`);
  assert.equal(p.stderr, '', `unexpected Python ${action} diagnostics`);
  return JSON.parse(p.stdout);
}

function sender(attempt) {
  assert.deepEqual(readdirSync(join(root, 'plant')), ['sender.json']);
  const marker = py('sender', attempt);
  assert.equal(marker.attempt, attempt);
  assert.match(marker.sha256, /^[a-f0-9]{64}$/);
  return marker.sha256;
}

function observe(original) {
  const o = py('observe');
  assert.equal(o.count, 1, 'receiver effect count');
  assert.ok(Array.isArray(o.records));
  assert.equal(o.records.length, 1);

  const r = o.records[0];
  assert.equal(r.work_id, K);
  assert.equal(r.effect, TEXT);
  assert.equal(typeof r.receipt, 'string');
  assert.ok(r.receipt.length > 0);
  assert.equal(r.sha256, sha(r.receipt));

  if (original) assert.deepEqual(r, original, 'receiver record changed');
  return r;
}

function verifyResponse(v, expected, original) {
  if (expected !== 'ACKED') {
    assert.deepEqual(v, { status: expected });
    return;
  }

  assert.equal(v.status, 'ACKED');
  assert.equal(v.work_id, K);
  assert.equal(v.receipt, original.receipt);
  assert.equal(v.sha256, original.sha256);
  assert.equal(sha(v.receipt), original.sha256);
  assert.equal(v.result.state, 'ACKED');
  assert.equal(v.result.work_id, K);
  assert.equal(v.result.receipt, original.receipt);
  assert.ok(!Object.hasOwn(v, 'sender_disagrees'));
}

async function serve() {
  const [, allowed] = cases.find(([name]) => name === phase);
  const server = new McpServer({ name: 'synthetic-receiver-lab', version: '1.0.0' });
  const transport = new StdioServerTransport();
  let used = false;

  const inputSchema = fromJsonSchema({
    type: 'object',
    additionalProperties: false,
    required: ['operation', 'key'],
    properties: {
      operation: { type: 'string', enum: ['start', 'retry', 'lookup'] },
      key: { type: 'string', enum: [K, 'synthetic-work-02'] },
      text: { type: 'string', enum: [TEXT, TEXT + '!'] },
      principal: { type: 'string', enum: ['other'] }
    }
  });

  server.registerTool(TOOL, {
    description: 'Run one allowlisted synthetic delivery operation.',
    inputSchema
  }, async input => {
    assert.equal(used, false);
    used = true;
    assert.deepEqual({ ...input }, allowed);

    const attempt = randomUUID().replaceAll('-', '');
    const args = [
      '--operation', allowed.operation,
      '--key', allowed.key,
      '--principal', phase === 'wrong' ? 'other' : OWNER,
      '--attempt', attempt
    ];

    if (Object.hasOwn(allowed, 'text')) args.push('--text', allowed.text);

    const p = py('worker', ...args);
    assert.equal(p.stderr, '', 'unexpected worker diagnostics');

    if (phase === 'lost') {
      assert.equal(p.status, LOST);
      assert.equal(p.stdout, '');
      const digest = sender(attempt);

      process.once('exit', code => {
        writeSync(2, json({
          event: 'lost-response',
          pid: process.pid,
          workerExit: p.status,
          workerStdoutBytes: 0,
          serverExit: code,
          attempt,
          sha256: digest
        }) + '\n');
      });

      process.exit(LOST);
    }

    assert.equal(p.status, 0);
    const envelope = JSON.parse(p.stdout);
    assert.equal(envelope.attempt, attempt);
    assert.ok(envelope.response && typeof envelope.response === 'object');

    return {
      content: [{
        type: 'text',
        text: json({ pid: process.pid, response: envelope.response })
      }]
    };
  });

  const watchdog = setTimeout(() => process.exit(124), TIMEOUT + 30_000);
  watchdog.unref();

  await server.connect(transport);
}

async function bounded(promise, ms, label) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(`${label} timeout`)), ms);
      })
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function closedError(error) {
  return error?.code === "CONNECTION_CLOSED" && error?.message === "Connection closed";
}

async function request(name, input) {
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: [SELF, 'server', root, source, python, dependencies, consumer, name],
    cwd: root,
    env: { ...env },
    stderr: 'pipe'
  });

  const client = new Client({ name: 'synthetic-lab-client', version: '1.0.0' });
  let diagnostics = '';
  let closed = false;
  let resolveClosed;

  const disconnected = new Promise(resolve => { resolveClosed = resolve; });
  client.onclose = () => {
    closed = true;
    resolveClosed();
  };

  const stderr = transport.stderr;
  assert.ok(stderr, 'missing server diagnostic pipe');
  stderr.setEncoding('utf8');

  const drained = new Promise((resolve, reject) => {
    stderr.on('data', chunk => {
      diagnostics += chunk;
      if (diagnostics.length > 16_384) reject(new Error('excess server diagnostics'));
    });
    stderr.once('end', resolve);
    stderr.once('error', reject);
  });
  drained.catch(() => {});

  try {
    await bounded(client.connect(transport), 20_000, 'connect');

    const pid = transport.pid;
    if (pid != null) assert.ok(Number.isSafeInteger(pid) && pid > 0);

    const listed = await bounded(client.listTools(), 15_000, 'listTools');
    assert.deepEqual(listed.tools.map(t => t.name), [TOOL]);
    assert.equal(listed.tools[0].inputSchema.type, 'object');
    assert.equal(closed, false);

    const call = bounded(
      client.callTool({ name: TOOL, arguments: input }, undefined, {
        timeout: TIMEOUT + 10_000
      }),
      TIMEOUT + 15_000,
      'callTool'
    );

    if (name === 'lost') {
      let failure;
      try {
        await call;
      } catch (error) {
        failure = error;
      }

      assert.ok(closedError(failure), 'expected MCP connection-closed rejection');
      await bounded(disconnected, 5_000, 'disconnect');
      await bounded(drained, 5_000, 'server diagnostics');

      const marker = JSON.parse(diagnostics);
      assert.equal(marker.event, 'lost-response');
      assert.equal(marker.workerExit, LOST);
      assert.equal(marker.workerStdoutBytes, 0);
      assert.equal(marker.serverExit, LOST);
      assert.match(marker.attempt, /^[a-f0-9]{32}$/);
      assert.equal(marker.sha256, sender(marker.attempt));
      if (pid != null) assert.equal(marker.pid, pid);

      return {
        pid: marker.pid,
        status: 'CONNECTION_CLOSED',
        workerExit: marker.workerExit,
        serverExit: marker.serverExit,
        digest: marker.sha256
      };
    }

    const result = await call;
    assert.ok(!result.isError, 'MCP tool returned an error');
    assert.equal(result.content.length, 1);
    assert.equal(result.content[0].type, 'text');

    const body = JSON.parse(result.content[0].text);
    if (pid != null) assert.equal(body.pid, pid);
    assert.equal(diagnostics, '');

    return {
      pid: body.pid,
      status: body.response.status,
      response: body.response
    };
  } finally {
    await bounded(client.close(), 10_000, 'close');
  }
}

async function test() {
  assert.deepEqual(py('init'), { initialized: true });
  assert.deepEqual(readdirSync(join(root, 'plant')), []);

  const pids = new Set();
  let original;

  for (const [name, input, expected] of cases) {
    report.active = name;

    if (original) observe(original);

    const result = await request(name, input);
    assert.ok(Number.isSafeInteger(result.pid) && result.pid > 0);
    assert.notEqual(result.pid, process.pid);
    assert.ok(!pids.has(result.pid), 'server PID reused');
    pids.add(result.pid);

    assert.equal(result.status, expected);

    const record = observe(original);

    if (name === 'lost') {
      assert.equal(record.sha256, result.digest);
      original = record;
    } else {
      verifyResponse(result.response, expected, original);
    }

    report.tests.push({
      name,
      pid: result.pid,
      status: result.status,
      ...(name === 'lost' ? {
        workerExit: result.workerExit,
        workerStdoutBytes: 0,
        serverExit: result.serverExit
      } : {}),
      receiverCount: 1,
      workId: record.work_id,
      effect: record.effect,
      receiptSha256: record.sha256,
      originalRecordVerified: true
    });
  }

  assert.equal(pids.size, cases.length);
  assert.deepEqual(readdirSync(join(root, 'plant')), ['sender.json']);
  delete report.active;
  report.distinctServerPids = pids.size;
  report.status = 'PASS';
}

try {
  validate();
  await sdk();

  if (SERVER) {
    await serve();
  } else {
    report.sdk = '2.6.0';
    await test();
    process.stdout.write(json(report) + '\n');
  }
} catch (error) {
  process.exitCode = 1;

  if (SERVER) {
    writeSync(2, json({ event: 'server-failure', type: error.name }) + '\n');
  } else {
    report.status = 'FAIL';
    report.error = {
      type: error.name,
      code: error.code ?? null,
      message: error instanceof assert.AssertionError
        ? error.message.split('\n')[0].slice(0, 160)
        : 'Lab execution failed'
    };
    process.stdout.write(json(report) + '\n');
  }
}
