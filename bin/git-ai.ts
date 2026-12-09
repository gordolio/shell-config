#!/usr/bin/env bun
// git ai - AI-assisted Conventional Commit (Bun + TypeScript).
//
// Generates type/scope/subject/body from the staged diff, then drives the
// repo's *configured* commitizen adapter (cz-conventional-changelog,
// cz-customizable, commitlint's cz, …) with those values prefilled, so you
// press enter through (or edit), then commits. pre-commit still runs.
//
// If the repo has no commitizen installed, it falls back to assembling the
// message itself and opening `git commit -e` with it prefilled in the editor.
//
// Backend is required — a filter that reads the prompt on stdin and prints the
// completion on stdout (no default; aborts if unset). The tracked gitconfig
// points cz-ai.cmd at bin/git-ai-backend, which picks ollama/codex/claude per
// machine via cz-ai.backend (set in ~/.gitconfig.local, not tracked — see
// git-ai-backend). Any other filter command also works directly, e.g.:
//   git config --global cz-ai.cmd "ollama run qwen2.5-coder:7b"
// Show the model's reasoning live (thinking models):
//   git config --global cz-ai.stream true
// Also dump the raw model output above the parsed suggestion:
//   git config --global cz-ai.verbose true
//
// Alias: [alias] ai = "!~/src/shell-config/bin/git-ai.ts"

import {execSync, spawn, spawnSync} from 'node:child_process';
import {createRequire} from 'node:module';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

type AiDefaults = {type: string; scope: string; subject: string; body: string};

const gitConfig = (key: string): string => {
  const r = spawnSync('git', ['config', '--get', key], {encoding: 'utf8'});
  return r.status === 0 ? r.stdout.trim() : '';
};

const repoRoot = execSync('git rev-parse --show-toplevel', {encoding: 'utf8'}).trim();
const requireFromRepo = createRequire(path.join(repoRoot, 'node_modules', 'index.js'));

// --- commitizen adapter resolution -----------------------------------------
// commitizen is optional. When present, we drive the repo's *configured*
// adapter (not just cz-conventional-changelog) and prefill the AI's values by
// patching each prompt question's `default`. When absent, main() falls back to
// a plain `git commit -e` with the assembled message. We load the adapter's own
// package entry (not its engine), so it sets its own widths/types — which also
// sidesteps the old "max NaN chars" subject-prompt bug we had to work around.

const readJson = (file: string): {[k: string]: unknown} | null => {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch {
    return null;
  }
};

// Where a repo declares its commitizen adapter: package.json
// config.commitizen.path, or a JSON .czrc / .cz.json with a `path`. Empty when
// unconfigured — we then try cz-conventional-changelog by default.
const adapterPathFromConfig = (): string => {
  const pkg = readJson(path.join(repoRoot, 'package.json')) as
    | {config?: {commitizen?: {path?: unknown}}}
    | null;
  if (typeof pkg?.config?.commitizen?.path === 'string') return pkg.config.commitizen.path;
  for (const f of ['.czrc', '.cz.json']) {
    const cfg = readJson(path.join(repoRoot, f)) as {path?: unknown} | null;
    if (typeof cfg?.path === 'string') return cfg.path;
  }
  return '';
};

type Prompter = (cz: unknown, commit: (m: string) => void) => void;

// Bun resolves bare specifiers from its global install cache
// (~/.bun/install/cache) when they're absent from the repo's node_modules — so a
// non-Node repo (a dotfiles repo, say) would "find" inquirer and an adapter that
// were never installed here, then crash when that cached inquirer's API doesn't
// match what the adapter expects. Guard every lookup: accept a module only if it
// physically resolves under repoRoot. A cache hit (or a miss) returns null, and
// loadCommitizen then reports no stack so main() falls back to `git commit -e`.
const resolveInRepo = (spec: string): string | null => {
  try {
    const resolved = requireFromRepo.resolve(spec);
    return resolved.startsWith(repoRoot + path.sep) ? resolved : null;
  } catch {
    return null;
  }
};

// Resolve and load the adapter's prompter plus the inquirer it expects, both
// from the repo's node_modules. Returns null if no commitizen stack is present.
const loadCommitizen = (): {prompter: Prompter; inquirer: unknown} | null => {
  const inquirerPath = resolveInRepo('inquirer');
  if (!inquirerPath) return null;
  const inquirer = requireFromRepo(inquirerPath);
  const configured = adapterPathFromConfig();
  const candidates = configured ? [configured] : ['cz-conventional-changelog'];
  for (const id of candidates) {
    // Try as a bare module name, then as a repo-relative path (covers a
    // configured "./node_modules/cz-customizable" or a local adapter file).
    for (const spec of [id, path.resolve(repoRoot, id)]) {
      const resolved = resolveInRepo(spec);
      if (!resolved) continue; // absent here (or only in Bun's cache) — skip
      try {
        const mod = requireFromRepo(resolved) as {
          prompter?: Prompter;
          default?: {prompter?: Prompter};
        };
        const prompter = mod?.prompter ?? mod?.default?.prompter;
        if (typeof prompter === 'function') return {prompter, inquirer};
      } catch {
        // present but failed to load — try the next candidate/spec
      }
    }
  }
  return null;
};

const expandTilde = (p: string): string =>
  p.startsWith('~/') ? path.join(os.homedir(), p.slice(2)) : p;

// Does this repo launch commitizen from a prepare-commit-msg hook? If so, a
// plain `git commit` already opens the adapter, so driving it in-process too
// would prompt twice (and discard our message). We can't just trust one path —
// git's hook can sit in a few places — so we scan every plausible location for a
// commitizen invocation. When found, main() defers to the hook and prefills it
// via CZ_* env vars instead of prompting in-process.
const hasCommitizenPrepareHook = (): boolean => {
  // <git-dir>/hooks is git's default, and also where a dispatcher hooksPath
  // (e.g. a global core.hooksPath that chains to repo-local hooks) ends up.
  // Derive it from the git dir directly — `git rev-parse --git-path hooks` would
  // instead echo core.hooksPath when that's set, hiding the chained-to hook.
  const gitDir = execSync('git rev-parse --absolute-git-dir', {encoding: 'utf8'}).trim();
  const gitDirHooks = path.join(gitDir, 'hooks');
  const candidates = new Set<string>([path.join(gitDirHooks, 'prepare-commit-msg')]);
  // core.hooksPath, if set, is where git looks instead (git expands a leading ~/,
  // and resolves a relative value against the work tree root).
  const configured = gitConfig('core.hooksPath');
  if (configured) {
    const dir = path.resolve(repoRoot, expandTilde(configured));
    candidates.add(path.join(dir, 'prepare-commit-msg'));
    // husky v9 keeps thin wrappers in `.husky/_` that source the real hook in `.husky/`.
    if (path.basename(dir) === '_') candidates.add(path.join(dir, '..', 'prepare-commit-msg'));
  }
  const invokesCz = /\b(cz|git-cz|commitizen)\b/;
  for (const f of candidates) {
    try {
      // Strip full-line comments first: our own tracked global hook mentions
      // "commitizen" in a comment explaining unrelated behavior, which would
      // otherwise false-positive here and make every repo look cz-enabled.
      const code = fs
        .readFileSync(f, 'utf8')
        .split('\n')
        .filter(line => !/^\s*#/.test(line))
        .join('\n');
      if (invokesCz.test(code)) return true;
    } catch {
      // hook absent at this path — try the next
    }
  }
  return false;
};

// Wrap inquirer so the adapter's questions get our AI values as their defaults.
// We never assume a fixed field set: we intercept the questions array the
// adapter passes to .prompt() and patch by question `name`, so custom adapters
// (cz-customizable scopes/types, etc.) prefill too wherever names line up.
const aiInquirer = (inquirer: unknown, ai: AiDefaults): unknown => {
  const defaults: {[name: string]: string} = {
    type: ai.type,
    scope: ai.scope,
    subject: ai.subject,
    body: ai.body,
  };
  return new Proxy(inquirer as object, {
    get(target, prop, recv) {
      if (prop !== 'prompt') return Reflect.get(target, prop, recv);
      return (questions: Array<{name?: string; default?: unknown}>, ...rest: unknown[]) => {
        for (const q of questions ?? []) {
          const v = q?.name ? defaults[q.name] : '';
          if (v) q.default = v;
        }
        return (target as {prompt: (...a: unknown[]) => unknown}).prompt(questions, ...rest);
      };
    },
  });
};

// The backend is told to emit each field between unique boundary markers
// (=== CZ-TYPE ===, etc.) rather than JSON. Markers are far more robust for a small
// local model: we slice each value out by its own markers, so anything outside them
// (reasoning, prose, code fences, a `${…}` echoed from the diff) is ignored, and the
// values need no escaping — quotes, braces, colons, and newlines all pass through.
//
// A value runs from its own marker to the next "=== CZ-… ===" marker (or end of
// output, for the last field). The closing CZ-END marker just bounds the body.
const section = (raw: string, name: string): string => {
  const re = new RegExp(
    `===\\s*CZ-${name}\\s*===([\\s\\S]*?)(?:===\\s*CZ-[A-Z]+\\s*===|$)`,
    'i',
  );
  const m = raw.match(re);
  if (!m) return '';
  const val = m[1].trim();
  // Drop an unfilled <placeholder> the model echoed instead of replacing.
  return /^<.*>$/.test(val) ? '' : val;
};

const parseDefaults = (raw: string): AiDefaults => {
  const out: AiDefaults = {
    type: section(raw, 'TYPE'),
    scope: section(raw, 'SCOPE'),
    subject: section(raw, 'SUBJECT'),
    body: section(raw, 'BODY'),
  };
  // Markers present but nothing usable came out of them → flag the malformed case
  // (distinct from "no markers at all", which main reports as no usable suggestion).
  if (!out.type && !out.subject && /===\s*CZ-(TYPE|SUBJECT)\s*===/i.test(raw)) {
    process.stderr.write('(could not parse AI output; falling back to empty defaults)\n');
  }
  return out;
};

// Minimal ANSI styling — each helper no-ops when stderr isn't a TTY (piped,
// redirected, CI), so we never leak escape codes into captured output.
const sgr = (code: string) => (s: string) => (process.stderr.isTTY ? `\x1b[${code}m${s}\x1b[0m` : s);
const dim = sgr('2');
const bold = sgr('1');
const cyan = sgr('36');
const green = sgr('32');
const magenta = sgr('35');

// Show the AI's parsed choices before the prompter opens, so it's clear what
// the defaults you're about to enter-through actually are. Writes to stderr to
// stay clear of anything that might consume stdout. With verbose on, also dumps
// the raw model output that produced these choices.
const printDecision = (ai: AiDefaults, opts: {verbose: boolean; raw: string}): void => {
  if (opts.verbose) {
    process.stderr.write(dim('\n── raw AI output ──────────────────\n'));
    process.stderr.write(dim(opts.raw.trim() + '\n'));
    process.stderr.write(dim('───────────────────────────────────\n'));
  }
  const scope = ai.scope ? cyan(`(${ai.scope})`) : '';
  const header = `${green(ai.type || '?')}${scope}: ${bold(ai.subject || '(no subject)')}`;
  process.stderr.write(`\n${magenta('AI suggests:')} ${header}\n`);
  if (ai.body) process.stderr.write(`${dim('  body:')} ${ai.body}\n`);
  process.stderr.write('\n');
};

const startSpinner = (label: string, stream: boolean): ((done: string) => void) => {
  if (stream || !process.stderr.isTTY) {
    process.stderr.write(label + '\n');
    return () => {};
  }
  const frames = ['-', '\\', '|', '/'];
  let i = 0;
  const t = setInterval(() => {
    process.stderr.write(`\r${frames[i++ % frames.length]} ${label}`);
  }, 90);
  return (done: string) => {
    clearInterval(t);
    // \x1b[K erases from the cursor to end of line, so a shorter "done" message
    // doesn't leave the tail of the longer spinner line behind.
    process.stderr.write(`\r\x1b[K${done}\n`);
  };
};

// Subject length limit. cz-conventional-changelog caps the whole header
// ("type(scope): subject") at 100 chars, so its subject prompt allows
// 100 - len("type(scope): ") — 73 for "refactor(creator-connect): ". We also cap
// the subject at 73 on its own so short type/scope combos stay terse.
const MAX_SUBJECT = 73;
const MAX_HEADER = 100;
const MAX_SHORTEN_RETRIES = 2;

const headerPrefix = (ai: AiDefaults): string =>
  ai.type ? `${ai.type}${ai.scope ? `(${ai.scope})` : ''}: ` : '';

const subjectLimit = (ai: AiDefaults): number =>
  Math.min(MAX_SUBJECT, MAX_HEADER - headerPrefix(ai).length);

// Follow-up prompt for an over-long subject. Deliberately omits the diff: the
// first answer's type/scope/subject/body already summarize the change, so the
// retry costs a few hundred tokens instead of resending the whole diff.
const buildShortenPrompt = (ai: AiDefaults, limit: number): string =>
  [
    `This Conventional Commit subject is ${ai.subject.length} characters; the limit is ${limit}.`,
    `Rewrite it to at most ${limit} characters: imperative mood, no trailing period,`,
    'same meaning. Cut filler words and drop detail the body already covers.',
    '',
    `Type: ${ai.type}`,
    `Scope: ${ai.scope || '(none)'}`,
    `Subject: ${ai.subject}`,
    `Body: ${ai.body || '(none)'}`,
    '',
    'Output only the new subject between these exact markers, nothing else:',
    '',
    '=== CZ-SUBJECT ===',
    '<shortened subject>',
    '=== CZ-END ===',
  ].join('\n');

const buildPrompt = (diff: string): string =>
  [
    'Generate a Conventional Commit message for the staged git diff below.',
    'Output each field between the exact boundary markers shown — nothing outside',
    'the markers, no prose or commentary, no code fences. Keep the marker lines',
    'exactly as written and replace each <…> with the value:',
    '',
    '=== CZ-TYPE ===',
    '<one of: feat fix docs style refactor perf test build ci chore revert>',
    '=== CZ-SCOPE ===',
    '<short lowercase area, or blank>',
    '=== CZ-SUBJECT ===',
    `<imperative, <=${MAX_SUBJECT} chars, no trailing period>`,
    '=== CZ-BODY ===',
    '<optional longer explanation, or blank>',
    '=== CZ-END ===',
    '',
    'For CZ-SCOPE: pick a short lowercase area/module name derived from the changed' +
      ' files (a directory, package, or feature, e.g. "auth" or "parser"). Leave it' +
      ' blank only if the change is genuinely repo-wide with no single area.',
    '',
    'Diff:',
    diff,
  ].join('\n');

// `ok` distinguishes a backend that produced a completion from one that failed
// (couldn't spawn, or exited non-zero — e.g. an asdf shim with no node version,
// an auth error, a bad config path). main() aborts on failure rather than
// silently committing with empty defaults, which just looked like "(no subject)".
type AiResult = {out: string; ok: boolean};

// Label the spinner with the backend actually in use. `cz-ai.backend` (set when
// cz-ai.cmd points at bin/git-ai-backend) is the readable name (ollama/codex/
// claude); otherwise fall back to the configured command's own executable name,
// so a direct `cz-ai.cmd` (e.g. "cn -p") still shows something meaningful.
const backendLabel = (aiCmd: string): string => {
  const backend = gitConfig('cz-ai.backend');
  if (backend) return backend;
  const first = aiCmd.trim().split(/\s+/)[0] ?? aiCmd;
  return first.split('/').pop() || first;
};

const runAi = (
  aiCmd: string,
  stream: boolean,
  prompt: string,
  what = 'Generating commit message',
): Promise<AiResult> =>
  new Promise(resolve => {
    const stop = startSpinner(`${what} via ${backendLabel(aiCmd)}...`, stream);
    const child = spawn('/bin/sh', ['-c', aiCmd], {stdio: ['pipe', 'pipe', 'inherit']});
    let out = '';
    child.stdout.on('data', chunk => {
      out += chunk;
      if (stream) process.stderr.write(chunk); // show thinking/output live
    });
    // `error` fires only when the backend can't be spawned at all (e.g. /bin/sh
    // missing). A backend that runs but exits non-zero comes through `close`
    // with a non-zero code — that's the case the old handler ignored.
    child.on('error', err => {
      stop(`[ai failed to start: ${err.message}]`);
      resolve({out: '', ok: false});
    });
    child.on('close', code => {
      if (code !== 0) {
        stop(`[ai backend exited ${code}] — see its output above`);
        resolve({out, ok: false});
        return;
      }
      stop('Commit message ready.');
      resolve({out, ok: true});
    });
    child.stdin.write(prompt);
    child.stdin.end();
  });

// Write `message` to a temp file and commit it (pre-commit hooks still run).
// With `edit`, git opens the editor on the message first (the no-commitizen
// path, so you still get a review/edit step). Returns git's exit status.
const writeCommit = (message: string, edit = false): number => {
  const msgFile = path.join(os.tmpdir(), `git-ai-msg-${process.pid}.txt`);
  fs.writeFileSync(msgFile, message);
  const args = ['commit', ...(edit ? ['-e'] : []), '-F', msgFile];
  const r = spawnSync('git', args, {stdio: 'inherit'});
  fs.unlinkSync(msgFile);
  return r.status ?? 0;
};

// Assemble a Conventional-Commit-formatted message from the AI's parsed fields,
// for the no-commitizen path. Falls back to a bare subject if no type was given.
const assembleMessage = (ai: AiDefaults): string => {
  const scope = ai.scope ? `(${ai.scope})` : '';
  const header = ai.type ? `${ai.type}${scope}: ${ai.subject}` : ai.subject;
  return (ai.body ? `${header}\n\n${ai.body}` : header) + '\n';
};

// Commit by letting the repo's prepare-commit-msg hook drive commitizen, but
// seed the adapter's prompts with our AI values via the CZ_* env vars that
// cz-conventional-changelog / cz-customizable read as defaults. Empty values are
// falsy to those adapters, so they fall through to the adapter's own default.
// Plain `git commit` (no -F) so the hook owns the message; stdio inherited so
// the hook's `exec < /dev/tty` prompt reaches the terminal. Returns git's status.
const commitViaHook = (ai: AiDefaults): number => {
  const r = spawnSync('git', ['commit'], {
    stdio: 'inherit',
    env: {
      ...process.env,
      CZ_TYPE: ai.type,
      CZ_SCOPE: ai.scope,
      CZ_SUBJECT: ai.subject,
      CZ_BODY: ai.body,
    },
  });
  return r.status ?? 0;
};

const main = async (): Promise<void> => {
  const diff = execSync('git diff --cached', {encoding: 'utf8', maxBuffer: 64 * 1024 * 1024});
  if (!diff.trim()) {
    console.error('Nothing staged. `git add` something first.');
    process.exit(1);
  }

  const aiCmd = gitConfig('cz-ai.cmd');
  if (!aiCmd) {
    console.error('cz-ai.cmd is not set. Configure a backend command, e.g.:');
    console.error('  git config --global cz-ai.cmd "cn -p"');
    process.exit(1);
  }
  const stream = gitConfig('cz-ai.stream') === 'true';
  const verbose = gitConfig('cz-ai.verbose') === 'true';

  const {out: raw, ok} = await runAi(aiCmd, stream, buildPrompt(diff));
  if (!ok) {
    console.error(`\nBackend command failed: ${aiCmd}`);
    console.error('Fix the backend (or update cz-ai.cmd), then retry. Nothing was committed.');
    process.exit(1);
  }
  const ai = parseDefaults(raw);
  // A clean exit with nothing parseable (no type and no subject) means the
  // backend ran but returned no usable JSON — warn instead of silently dropping
  // into an unprefilled prompt that looks like the no-commitizen fallback.
  if (!ai.type && !ai.subject) {
    process.stderr.write('(backend returned no usable suggestion; defaults will be empty)\n');
  }

  // Over-long subject: ask the backend to shorten just the subject, reusing the
  // first answer (see buildShortenPrompt) rather than regenerating from the diff.
  // A failed or unparseable retry keeps the current subject; if it is still too
  // long after the retries, the commitizen prompt is where you trim it by hand.
  let rawLog = raw;
  for (let attempt = 1; attempt <= MAX_SHORTEN_RETRIES; attempt++) {
    const limit = subjectLimit(ai);
    if (ai.subject.length <= limit) break;
    process.stderr.write(
      `(subject is ${ai.subject.length} chars, limit ${limit}; asking for a shorter one)\n`,
    );
    const retry = await runAi(aiCmd, stream, buildShortenPrompt(ai, limit), 'Shortening subject');
    rawLog += `\n── shorten attempt ${attempt} ──\n${retry.out}`;
    const shorter = retry.ok ? section(retry.out, 'SUBJECT') : '';
    if (!shorter) break;
    ai.subject = shorter;
  }
  if (ai.subject.length > subjectLimit(ai)) {
    process.stderr.write(
      `(subject still ${ai.subject.length} chars, over the ${subjectLimit(ai)} limit; trim it in the prompt)\n`,
    );
  }
  printDecision(ai, {verbose, raw: rawLog});

  // Repo runs commitizen from a prepare-commit-msg hook: defer to it (a plain
  // `git commit` triggers the prompt once, prefilled via CZ_*), rather than
  // driving the adapter in-process and getting prompted a second time by the hook.
  if (hasCommitizenPrepareHook()) {
    process.exit(commitViaHook(ai));
  }

  const cz = loadCommitizen();
  if (!cz) {
    // Generic repo: prefill the assembled message into the editor (git opens
    // $EDITOR; nothing is committed until you save & close).
    process.exit(writeCommit(assembleMessage(ai), true));
  }

  cz.prompter(aiInquirer(cz.inquirer, ai), (message: string) => {
    process.exit(writeCommit(message));
  });
};

if (import.meta.main) {
  await main();
}
