// The record of one test run, written by the runner itself and read by failures.py: what a check
// concludes comes from here, never from what tests print. max-failures.cjs opens it in the main
// process of vitest or Playwright; the classes below add the runner's events. One file per runner
// process, one JSON object per line:
//   start     the runner was launched
//   progress  failed tests so far
//   end       the runner reached its end: failed tests, failed files, errors outside tests, files
//             planned and run, and whether the run was cut short (bail, maxFailures, interrupt)
// A start without an end is a run that did not finish.
'use strict';
const fs = require('node:fs');
const path = require('node:path');

const RECORD = Symbol.for('buildbox.record'); // the file of this runner process
const VITEST = Symbol.for('buildbox.vitestReporter'); // factory the patched vitest calls

function write(event, fields) {
  const file = globalThis[RECORD];
  if (file) fs.appendFileSync(file, `${JSON.stringify({ event, ...fields })}\n`);
}

function open(folder, runner) {
  globalThis[RECORD] = path.join(folder, `${runner}-${process.pid}-${Date.now()}.jsonl`);
  write('start', { runner });
}

// vitest 2 (onPathsCollected, onFinished) and 3+ (onTestRunStart, onTestRunEnd).
class VitestRecord {
  failed = new Set();
  planned = 0;
  ended = false;

  onInit(vitest) {
    this.vitest = vitest;
    // vitest 2 leaves without a closing hook when it finds no test file and is allowed to.
    process.once('exit', (code) => {
      if (code === 0 && !this.announced && vitest.config.passWithNoTests) this.end([], [], false);
    });
    // The runner splits the files into shards after it has announced all of them: the number
    // planned for this process is what its sequencer returns.
    const sequencer = vitest.config.sequence?.sequencer?.prototype;
    if (!vitest.config.shard || !sequencer?.shard) return;
    const shard = sequencer.shard;
    const record = this;
    sequencer.shard = async function countShard(files) {
      const mine = await shard.call(this, files);
      record.sharded = mine.length;
      return mine;
    };
  }

  onPathsCollected(paths) {
    this.announced = true;
    this.planned = paths?.length ?? 0;
  }

  onTestRunStart(specifications) {
    this.announced = true;
    this.planned = specifications.length;
  }

  onTaskUpdate(packs) {
    const before = this.failed.size;
    for (const [id, result] of packs) {
      if (result?.state !== 'fail') continue;
      const type = this.vitest.state.idMap.get(id)?.type;
      if (type === 'test' || type === 'custom') this.failed.add(id);
    }
    if (this.failed.size > before) write('progress', { failed: this.failed.size });
  }

  onFinished(files = [], errors = []) {
    this.end(files, errors, false);
  }

  onTestRunEnd(modules, errors = [], reason = undefined) {
    this.end(modules.map((module) => module.task), errors, reason === 'interrupted', reason === 'failed');
  }

  end(files, errors, interrupted, reportedFailed = false) {
    if (this.ended) return;
    this.ended = true;
    let failed = 0;
    let ran = 0;
    const failedFiles = new Set();
    for (const file of files) {
      let red = false;
      const walk = (task) => {
        if (task.result?.state === 'fail') {
          red = true;
          if (task.type === 'test' || task.type === 'custom') failed += 1;
        }
        task.tasks?.forEach(walk);
      };
      walk(file);
      if (red) failedFiles.add(path.relative(process.cwd(), file.filepath).split(path.sep).join('/'));
      if (file.mode === 'skip' || file.mode === 'todo' || ['pass', 'fail', 'skip'].includes(file.result?.state)) ran += 1;
    }
    write('end', {
      failed,
      files: [...failedFiles],
      errors: errors.length,
      planned: this.sharded ?? this.planned,
      ran,
      cut: interrupted || Boolean(this.vitest.isCancelling),
      ok: !reportedFailed && !failed && !failedFiles.size && !errors.length,
    });
  }
}

// Playwright loads this module as one more reporter (PW_TEST_REPORTER).
class PlaywrightRecord {
  failed = new Set();
  planned = new Set();
  ran = new Set();
  errors = 0;

  printsToStdio() {
    return false;
  }

  onBegin(config, suite) {
    this.maxFailures = config.maxFailures;
    for (const test of suite.allTests()) this.planned.add(test.location.file);
  }

  onTestEnd(test) {
    this.ran.add(test.location.file);
    // Red after the last retry it gets.
    if (test.outcome() !== 'unexpected' || test.results.length <= test.retries || this.failed.has(test.id)) return;
    this.failed.add(test.id);
    write('progress', { failed: this.failed.size });
  }

  onError() {
    this.errors += 1;
  }

  onEnd(result) {
    write('end', {
      failed: this.failed.size,
      files: [],
      errors: this.errors,
      planned: this.planned.size,
      ran: this.ran.size,
      cut: result.status === 'interrupted' || result.status === 'timedout'
        || (this.maxFailures > 0 && this.failed.size >= this.maxFailures),
      ok: result.status === 'passed',
    });
  }
}

globalThis[VITEST] = () => new VitestRecord();

module.exports = PlaywrightRecord;
module.exports.open = open;
