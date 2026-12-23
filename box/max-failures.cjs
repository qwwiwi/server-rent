// Preloaded into the test runners of a repository whose check script we do not control
// (NODE_OPTIONS=--require, see check-frontend-full.sh and part.sh). In the main process
// of vitest or Playwright it
//  - adds the runner's own option to stop after the number of failed tests in the file
//    `max-failures` (not when BUILDBOX_NO_BAIL is set, and not over a limit on the command line);
//  - when BUILDBOX_REPORT_DIR names a folder, opens the run record there and puts our reporter
//    next to the repository's own (run-record.cjs).
// Every other node process and other runner commands are left alone.
'use strict';
const fs = require('node:fs');
const nodeModule = require('node:module');
const path = require('node:path');

const REPORTERS = 'function createReporters(reporterReferences, ctx) {';

// vitest has no option that adds a reporter without replacing the configured ones: the list is
// extended where vitest builds it. A version without that function leaves a record without an
// end, which is red.
function addVitestReporter() {
  nodeModule.registerHooks({
    load(url, context, nextLoad) {
      const loaded = nextLoad(url, context);
      if (!url.includes('/node_modules/vitest/dist/')) return loaded;
      const source = String(loaded.source);
      if (!source.includes(REPORTERS)) return loaded;
      const ours = "globalThis[Symbol.for('buildbox.vitestReporter')]()";
      const added = `${REPORTERS} reporterReferences = [...reporterReferences, ${ours}];`;
      return { ...loaded, source: source.replace(REPORTERS, added) };
    },
  });
}

function prepareRunner() {
  const script = process.argv[1];
  if (!script) return;
  const real = fs.realpathSync(script).split(path.sep).join('/');
  const command = process.argv[2];
  const has = (option) => process.argv.some((arg) => arg === option || arg.startsWith(`${option}=`));
  let runner;
  if (/\/node_modules\/(@playwright\/test|playwright)\/cli\.js$/.test(real)) {
    if (command === 'test') runner = 'playwright';
  } else if (/\/node_modules\/vitest\/vitest\.mjs$/.test(real)) {
    if (!['list', 'init', 'bench', 'typecheck', 'collect'].includes(command)) runner = 'vitest';
  }
  if (!runner) return;

  const folder = process.env.BUILDBOX_REPORT_DIR;
  // Only this process writes the record: what it starts (workers, a runner started by a test)
  // does not learn where it is.
  delete process.env.BUILDBOX_REPORT_DIR;
  // These only print something: no tests run, so no record.
  const runs = !['--help', '-h', '--version', '-v', '--list'].some(has);
  if (folder && runs) {
    require('./run-record.cjs').open(folder, runner);
    if (runner === 'playwright') process.env.PW_TEST_REPORTER = path.join(__dirname, 'run-record.cjs');
    else addVitestReporter();
  }

  if (process.env.BUILDBOX_NO_BAIL) return;
  const limit = fs.readFileSync(path.join(__dirname, 'max-failures'), 'utf8').trim();
  if (runner === 'playwright') {
    if (!has('--max-failures') && !has('-x')) process.argv.splice(3, 0, `--max-failures=${limit}`);
  } else if (!has('--bail')) {
    process.argv.splice(['run', 'watch', 'related'].includes(command) ? 3 : 2, 0, `--bail=${limit}`);
  }
}

try {
  prepareRunner();
} catch {
  // A preload must never break the process it was loaded into.
}
