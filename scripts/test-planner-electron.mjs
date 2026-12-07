// Exercise the current desktop entry through the host-owned Scheduler.
import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import handoff from '../desktop/sya-focus.cjs';

const scheduler = fileURLToPath(new URL('../', import.meta.url));
const host = handoff.findSyaApp(scheduler, process.env.SYA_UI_ROOT);
const env = { ...process.env };
if (env.TEST_PYTHON && !env.SYA_TEST_SCHEDULER_PYTHON) env.SYA_TEST_SCHEDULER_PYTHON = env.TEST_PYTHON;
for (const command of ['build', 'electron:build:main']) {
  execFileSync('npm', ['run', command], { cwd: host, stdio: 'inherit', env });
}
execFileSync(process.execPath, [path.join(host, 'scripts/test-scheduler-tree-electron.mjs')], {
  cwd: host, stdio: 'inherit', env,
});
