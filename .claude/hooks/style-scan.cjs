#!/usr/bin/env node
// PostToolUse hook for Edit/Write: flags secret-looking strings, em dashes, emoji and hype
// words in the file that was just edited. Exit 2 sends the findings back to Claude.
// It is an extra layer; the git pre-commit hook (scripts/hooks/pre-commit) is the real secret gate.
'use strict';

const fs = require('fs');
const path = require('path');

const MAX_BYTES = 2 * 1024 * 1024;

// Paths where the style rules do not apply (generated or local-only content).
// This file is skipped too: it has to name the hype words it looks for.
const SKIP_PREFIXES = [
  'plans/', '.claude/artifacts/', '.claude/tasks/', '.handoff/', '.herd-done/',
  '.claude/hooks/style-scan.cjs',
];
const SKIP_SUFFIXES = ['.lock', '.png', '.jpg', '.gif', '.webp', '.ico', '.pdf'];

const SECRET_PATTERNS = [
  ['OpenRouter key', /sk-or-v1-[0-9a-f]{64}/],
  ['Anthropic key', /sk-ant-[A-Za-z0-9_-]{20,}/],
  ['OpenAI key', /sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}/],
  ['LangSmith key', /\b(?:lsv2_(?:pt|sk|tr)_[A-Za-z0-9_]{20,}|ls__[A-Za-z0-9]{20,})/],
  ['GitHub token', /\bgh[pousr]_[A-Za-z0-9]{36,}/],
  ['AWS access key', /\bAKIA[0-9A-Z]{16}\b/],
  ['Private key block', /-----BEGIN [A-Z ]*PRIVATE KEY-----/],
];

const EM_DASH = /\u2014/;
// Extended_Pictographic also covers the copyright, registered and trade mark signs; allow those.
const EMOJI = /(?![\xA9\xAE\u2122])\p{Extended_Pictographic}/u;
const HYPE_WORDS = [
  'revolutionary', 'seamless', 'seamlessly', 'cutting-edge', 'game-changing', 'game changer',
  'world-class', 'best-in-class', 'next-generation', 'supercharge', 'blazing fast',
  'state-of-the-art', 'unleash', 'effortless',
];
// The trailing \w* also catches inflections such as "supercharged" or "unleashes".
const HYPE = new RegExp(`\\b(?:${HYPE_WORDS.map((w) => w.replace(/-/g, '\\-')).join('|')})\\w*`, 'i');

function relativeToProject(filePath) {
  const root = process.env.CLAUDE_PROJECT_DIR || process.cwd();
  return path.relative(root, path.resolve(filePath)).split(path.sep).join('/');
}

function shouldSkip(rel) {
  if (rel.startsWith('..')) return true;
  if (SKIP_PREFIXES.some((p) => rel.startsWith(p))) return true;
  return SKIP_SUFFIXES.some((s) => rel.toLowerCase().endsWith(s));
}

function scan(text) {
  const findings = [];
  text.split(/\r?\n/).forEach((line, i) => {
    const n = i + 1;
    for (const [kind, re] of SECRET_PATTERNS) {
      // Report the kind and line only; never echo the value.
      if (re.test(line)) findings.push(`line ${n}: possible ${kind} (value not shown)`);
    }
    if (EM_DASH.test(line)) findings.push(`line ${n}: em dash, use a plain hyphen`);
    if (EMOJI.test(line)) findings.push(`line ${n}: emoji`);
    const hype = line.match(HYPE);
    if (hype) findings.push(`line ${n}: hype word "${hype[0]}"`);
  });
  return findings;
}

function main() {
  let payload;
  try {
    payload = JSON.parse(fs.readFileSync(0, 'utf8') || '{}');
  } catch {
    return 0; // Not a hook payload; nothing to check.
  }
  const filePath = payload?.tool_input?.file_path;
  if (!filePath || !fs.existsSync(filePath)) return 0;

  const rel = relativeToProject(filePath);
  if (shouldSkip(rel)) return 0;
  if (fs.statSync(filePath).size > MAX_BYTES) return 0;

  const findings = scan(fs.readFileSync(filePath, 'utf8'));
  if (findings.length === 0) return 0;

  process.stderr.write(`style-scan: ${rel}\n${findings.map((f) => `  ${f}`).join('\n')}\n`);
  return 2;
}

if (require.main === module) {
  process.exitCode = main();
}

module.exports = { scan };
