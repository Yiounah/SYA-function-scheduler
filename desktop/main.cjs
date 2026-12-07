// FocusFlow is a launcher. Only SYA's FunctionHost owns the Scheduler service.
const { app, shell, dialog } = require('electron');
const { spawn } = require('node:child_process');
const path = require('node:path');
const { findSyaApp, hostUserDataDirectory } = require('./sya-focus.cjs');

app.whenReady().then(async () => {
  try {
    if (app.isPackaged) {
      await shell.openExternal('sya-planner://open');
    } else {
      const host = findSyaApp(app.getAppPath(), process.env.SYA_UI_ROOT);
      const profile = hostUserDataDirectory(process.env.SYA_UI_USER_DATA_DIR);
      const child = spawn(process.execPath, [path.join(host, 'scripts/electron-dev.mjs'), '--sya-open-scheduler'], {
        cwd: host, detached: true, stdio: 'ignore',
        env: { ...process.env, ELECTRON_RUN_AS_NODE: '1', ...(profile ? { SYA_UI_USER_DATA_DIR: profile } : {}) },
      });
      await new Promise((resolve, reject) => { child.once('spawn', resolve); child.once('error', reject); });
      child.unref();
    }
  } catch {
    dialog.showErrorBox('无法打开任务规划', '请先安装或启动 SYA 主应用，再进入任务页。');
  } finally {
    app.quit();
  }
});
