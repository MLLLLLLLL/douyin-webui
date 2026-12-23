// 与 ../douyin-get-Electron/src/sidecar-env.js 保持一致（那边是源头，桌面壳自身有单测）。
// 这里保留一份，供 ci_tests 在只检出后端仓库时校验 sidecar 环境契约。

const STRIP_KEYS = ["GH_TOKEN", "GITHUB_TOKEN", "RELEASES_GITHUB_TOKEN"];

export function buildSidecarEnv({
  port,
  runtimeRoot,
  runtimeBinDir,
  browsersDir,
  pathEnv,
  pathSep = ";",
  parentEnv = process.env,
}) {
  const env = { ...parentEnv };
  for (const key of STRIP_KEYS) {
    delete env[key];
  }
  env.DOUYIN_GET_HOST = "127.0.0.1";
  env.DOUYIN_GET_PORT = String(port);
  // Pin the desktop origin so inherited or dotenv proxy settings cannot reject local writes.
  env.DOUYIN_GET_PUBLIC_ORIGIN = `http://127.0.0.1:${port}`;
  env.DOUYIN_GET_RUNTIME_ROOT = runtimeRoot;
  env.DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH = "1";
  delete env.DOUYIN_GET_ACCESS_KEY;
  delete env.ASR_MODELS_DIR;
  delete env.ASR_SHERPA_MODEL_ROOT;
  if (browsersDir) {
    env.PLAYWRIGHT_BROWSERS_PATH = browsersDir;
  }
  env.DOUYIN_GET_OUTPUT_DIR_SANDBOX = "0";
  env.PATH = runtimeBinDir ? `${runtimeBinDir}${pathSep}${pathEnv || ""}` : pathEnv;
  if (runtimeBinDir) {
    const fileSep = pathSep === ";" ? "\\" : "/";
    env.NODE_PATH = `${runtimeBinDir}${fileSep}node_modules`;
  }
  return env;
}
