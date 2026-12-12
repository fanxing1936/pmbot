#!/usr/bin/env node
/**
 * pmbot 的 npm 启动器。
 *
 * 程序本体是 Python。这个启动器负责：
 *   1. 找到本机的 Python 3.11+
 *   2. 首次运行（或升级后）在 ~/.pmbot/venv 建一个独立虚拟环境并安装程序
 *   3. 把命令行参数原样转给 `python -m pmbot`
 *
 * 数据目录默认 ~/.pmbot（配置、数据库、.env 都在这里），可以用环境变量 PMBOT_HOME 改。
 * 强制重装：设置 PMBOT_REINSTALL=1 再运行一次。
 */
"use strict";

const { spawnSync, spawn } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const PKG_DIR = path.resolve(__dirname, "..");
const VERSION = require(path.join(PKG_DIR, "package.json")).version;
const HOME = process.env.PMBOT_HOME || path.join(os.homedir(), ".pmbot");
const VENV = path.join(HOME, "venv");
const IS_WIN = process.platform === "win32";
const VENV_PY = IS_WIN ? path.join(VENV, "Scripts", "python.exe") : path.join(VENV, "bin", "python");
const STAMP = path.join(VENV, ".pmbot-version");

function log(msg) {
  process.stderr.write(`[pmbot] ${msg}\n`);
}

function findPython() {
  const candidates = IS_WIN
    ? [["py", ["-3"]], ["python", []], ["python3", []]]
    : [["python3", []], ["python", []]];
  for (const [cmd, pre] of candidates) {
    const r = spawnSync(cmd, [...pre, "-c", "import sys;print(int(sys.version_info>=(3,11)))"], {
      encoding: "utf8",
    });
    if (r.status === 0 && r.stdout.trim() === "1") return [cmd, pre];
  }
  return null;
}

function run(cmd, args) {
  const r = spawnSync(cmd, args, { stdio: "inherit" });
  if (r.status !== 0) {
    log(`命令失败：${cmd} ${args.join(" ")}`);
    process.exit(r.status || 1);
  }
}

function ensureVenv() {
  const installed = fs.existsSync(STAMP) ? fs.readFileSync(STAMP, "utf8").trim() : "";
  if (fs.existsSync(VENV_PY) && installed === VERSION && !process.env.PMBOT_REINSTALL) return;

  const py = findPython();
  if (!py) {
    log("需要 Python 3.11 或更高版本。请先安装：https://www.python.org/downloads/");
    log("Windows 安装时记得勾选 “Add python.exe to PATH”。");
    process.exit(1);
  }
  fs.mkdirSync(HOME, { recursive: true });
  if (!fs.existsSync(VENV_PY)) {
    log(`首次运行：在 ${VENV} 创建 Python 环境……`);
    run(py[0], [...py[1], "-m", "venv", VENV]);
  }
  log(`安装 / 更新程序（版本 ${VERSION}），需要一两分钟……`);
  run(VENV_PY, ["-m", "pip", "install", "--disable-pip-version-check", "-q", "--upgrade", "pip"]);
  run(VENV_PY, ["-m", "pip", "install", "--disable-pip-version-check", "-q", "--upgrade", PKG_DIR]);
  fs.writeFileSync(STAMP, VERSION);
  log("安装完成。");
}

ensureVenv();

const child = spawn(VENV_PY, ["-m", "pmbot", ...process.argv.slice(2)], {
  stdio: "inherit",
  env: { ...process.env, PMBOT_HOME: HOME, PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" },
});
// Ctrl+C 由终端同时发给子进程，这里只需要不让 node 先退出
process.on("SIGINT", () => {});
child.on("exit", (code, signal) => process.exit(signal ? 1 : code ?? 0));
