<div align="center">

# Douyin WebUI

本地运行的抖音采集、直播监听与音频转写工作台<br/>
FastAPI 控制台 · React 19 界面 · CLI 入口

[![Version](https://img.shields.io/badge/version-v2.1.0-2563eb?style=flat-square)](./pyproject.toml)
[![Python / FastAPI](https://img.shields.io/badge/Python%20%2F%20FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![React 19 + Vite](https://img.shields.io/badge/React%2019%20%2B%20Vite-20232a?style=flat-square&logo=react&logoColor=61DAFB)](./frontend)
[![License: MIT](https://img.shields.io/badge/License-MIT-16a34a?style=flat-square)](./LICENSE)

</div>

> [!IMPORTANT]
> 本工具仅供学习、研究和在获得授权的范围内使用。使用前请确认符合抖音平台规则及适用法律法规。

## 功能

| 模块 | 能力 |
| --- | --- |
| 作品 / 主页 / 搜索采集 | 单条作品、用户主页、关键词搜索；可选画质、媒体下载、Excel，以及统一 SQLite + CSV 导出 |
| 深度采集 | 一次提交多个主页或作品链接，按需采集用户信息、作品、评论、回复和媒体；后台运行，可在进度页查看或取消 |
| 直播监听与录制 | 弹幕、礼物、观看人数、商品、可选视频录制；支持长期守候，关闭网页后服务器继续检测开播 |
| 直播转写与洞察 | 本地 sherpa / Whisper 或云端 ASR；实时文稿、下播最终文稿；本地规则洞察，以及经确认后的脱敏云端 AI 精析 |
| 本地文件转写 | 选择、拖入或填写服务器路径处理音视频；可只分离 WAV，也可走作品 / 主页「采集并转写」工作流 |
| 历史与设备下载 | 查询采集、直播、转写操作记录与数据追溯；将服务器媒体下载到当前设备，支持单文件与 ZIP |
| Cookie / API 配置 | 浏览器登录或导入 Cookie；管理 OpenAI 兼容、DashScope、MiMo 等 API Profile 与模型 |

默认只监听 `127.0.0.1`。输出目录默认限制在 `datas/`。云端转写和 AI 洞察分别要求显式确认上传 / 费用与数据授权。

## 技术栈

| 层 | 技术 |
| --- | --- |
| 后端 | Python 3.10+、FastAPI、Uvicorn |
| 前端 | React 19、shadcn/ui、Vite、Tailwind CSS |
| 签名与协议 | Node.js（请求签名）、`static/Live.proto`（直播帧） |
| 媒体 | ffmpeg / ffprobe |
| 本地 ASR | sherpa-onnx、faster-whisper |
| 运行时密钥 | 仅保存在 gitignore 的 `datas/secrets/.env` 与本机配置中 |

## 项目结构

```text
douyin-webui/
├── web_server.py             # FastAPI Web 服务与 API
├── app_entry.py              # 统一 CLI 入口
├── main.py                   # 作品 / 主页 / 搜索采集核心逻辑
├── frontend/                 # React 19 + shadcn/ui + Vite 源码
├── dy_live/                  # 直播监听、录制、实时转写
├── services/
│   ├── collect/              # 采集、存储、导出与深度采集编排
│   ├── transcribe/           # 转写任务与采集转写工作流
│   ├── asr/                  # sherpa、Whisper、云端 ASR
│   ├── api_profiles/         # API Profile 与模型目录
│   └── history_db.py         # 操作历史与数据追溯
├── src/douyin_get/           # 配置、Cookie、签名和 HTTP 安全
├── cookie/                   # Playwright Cookie 登录与刷新
├── request_builder/          # 请求参数、头和协议构造
├── utils/                    # 路径、认证、导出、日志等公共工具
├── static/                   # 后端 proto；前端构建产物输出到 static/react/
├── third_party/js/           # 直播签名脚本
├── packaging/                # 本地 Docker、1Panel 与服务器部署模板
├── ci_tests/                 # CI 回归测试
├── docs/                     # 1Panel / 服务器部署说明
└── datas/                    # 运行时数据（不要提交凭证和模型）
```

## 快速开始

### 环境要求

- Python 3.10 或更高版本
- Node.js：前端构建，以及部分抖音请求签名
- ffmpeg 与 ffprobe：直播录制、音频提取和转写。可放入系统 `PATH`，或按 [third_party/README.md](./third_party/README.md) 放到 `third_party/bin/`
- Chromium：仅在使用浏览器登录 Cookie 时需要，由 Playwright 安装

### 本地开发

```bash
git clone https://github.com/MLLLLLLLL/douyin-webui.git
cd douyin-webui
python -m pip install -r requirements.txt
npm ci --prefix frontend
npm run frontend:build
playwright install chromium
python web_server.py
```

浏览器打开 [http://127.0.0.1:8000](http://127.0.0.1:8000)。FastAPI 直接提供 `static/react/` 中的构建产物。前端开发可另开终端运行 `npm run frontend:dev`，Vite 会把 `/api` 与 `/auth` 代理到后端。

如果只使用已导入的 Cookie，可以跳过 Chromium 安装。也可以安装项目入口：

```bash
python -m pip install -e .
douyin-get --mode check
```

首次使用进入「设置 → Cookie 管理」确认状态，再到「作品采集」提交一个作品链接。顶栏问号可打开「使用说明」。

### 安装检查

```bash
python app_entry.py --mode check
python -m pytest ci_tests -q
```

### Docker / 1Panel

本机 Docker：

```bash
docker compose -f packaging/local/compose.yml up -d
```

访问 [http://127.0.0.1:5098](http://127.0.0.1:5098)。说明见 [packaging/local/README.md](./packaging/local/README.md)。

已安装 1Panel 的服务器可按 [1Panel 部署](./docs/1Panel部署.md) 使用 `packaging/1panel/compose.yml`。Ubuntu + systemd + Nginx 方案见 [服务器部署](./docs/服务器部署.md)，模板位于 `packaging/server/`。

## Web 控制台

| 页面 | 用途 |
| --- | --- |
| 直播工作台 | 添加直播间，监听事件、录制、语音转写，查看实时日志、历史场次和本场洞察 |
| 作品采集 | 单条作品、用户主页、关键词搜索、深度采集 |
| 文件转写 | 本地转写 / 音频分离，或创建采集转写工作流 |
| 采集进度 | 查看采集任务进度、网速和取消操作 |
| 历史记录 | 查询操作记录、详情、数据追溯与统计 |
| 设备下载 | 将服务器上的媒体保存到当前电脑或手机 |
| 运行总览 | Cookie 状态、今日采集、运行中任务、识别引擎就绪情况 |
| 设置 | API 配置、Cookie 管理；桌面壳环境下还可查看桌面版信息 |

## 采集与深度采集

「作品采集」提供：

- **单条作品**：粘贴视频或图文作品链接
- **用户主页**：支持采集会话、断点续采和跳过已完成作品
- **关键词搜索**：可设置排序、发布时间、时长、内容类型、看过 / 未看过范围和数量（1–200）

三种模式均可选择自动 / 最高 / 1080p / 720p / 540p / 最低画质、媒体下载、Excel、统一 SQLite + CSV 导出和输出目录。默认输出分别位于 `datas/Downloads/single/`、`user/`、`search/`。

「深度采集」每行填写一个用户主页或作品链接（最多 50 个），勾选用户信息、作品列表、评论、回复和媒体下载。任务立即返回并在后台执行，最多同时运行 3 个深度采集任务，默认输出到 `datas/Downloads/deep/`。

## 直播监听、转写与洞察

「直播工作台」支持完整直播间链接或房间号，按需开启弹幕、礼物、观看人数、商品、录制和语音转写。可选隐私脱敏，使观众昵称以不可逆标识落盘。

长期守候需先在「设置 → API 配置」添加支持直播云转写的 API 与模型，再输入房间号或 `https://live.douyin.com/房间号`，勾选「长期守候」。服务器默认每 60 秒检查；开播后同时采集弹幕和转写语音，只保存弹幕和文稿。网页关闭不影响守候；服务器重启会恢复已启用订阅。

- 实时日志默认显示最近 300 条，可筛选并加载更早记录。完整 JSONL 位于 `datas/live_logs/`
- 语音转写可选自动、本地 sherpa、Whisper 或云端引擎。实时结果可导出 CSV、TXT、Markdown
- 云端直播转写不保存完整录音；分片在识别和文字保存后删除
- 「本场洞察」默认使用本地词典规则。勾选同意后才会把昵称脱敏的抽样弹幕发送给云端 AI

## 文件转写

「文件转写」可选择媒体文件、拖入文件，或填写服务所在电脑的文件路径。普通浏览器选择或拖放时会上传到 `datas/transcribe/drafts/`；部署方关闭媒体上传时只保留服务器路径输入。

| 引擎 | 说明 |
| --- | --- |
| `sherpa` | 本地中文 sherpa-onnx / SenseVoice，通常无需 GPU |
| `whisper` | 本地 faster-whisper；创建任务前需先缓存模型 |
| `qwen_audio_flash` | 云端 qwen-audio ASR，支持上下文增强 |
| `mimo_asr` | MiMo-V2.5-ASR 云端预设，可在设置页切换按量付费与 Token Plan |

云端任务必须确认音频会上传到第三方并可能产生费用。单次云端音频上限 2 小时。也可从单个作品或用户主页创建「采集并转写」工作流。

本地 ASR 模型缓存在 `datas/asr_models/`。需要时可调用 `POST /api/asr/download-model`，或按引擎文档自行放入对应目录。

## 命令行

```bash
# 单条作品
python app_entry.py --mode data --data-mode single --work-url "https://www.douyin.com/video/作品ID" --save-media --save-excel

# 用户主页
python app_entry.py --mode data --data-mode user --user-url "https://www.douyin.com/user/用户ID" --save-excel

# 关键词搜索
python app_entry.py --mode data --data-mode search --query "美食探店" --save-excel

# 直播监听
python app_entry.py --mode live --live "https://live.douyin.com/房间号"

# 运行环境检查
python app_entry.py --mode check

# 浏览器捕获 Cookie
python app_entry.py --mode capture-cookies --yes
```

遗留的 `--mode batch` 与 `/api/batch/*` 已移除。页面操作说明见 [使用指南](./使用指南.md)。

## 配置与 Cookie 安全

运行时密钥与 Cookie 只应保存在本机的 `datas/secrets/.env`，或通过控制台「设置」页写入。不要把真实 Cookie、API Key、访问密钥提交到 Git、截图或发给他人。

本机可在「设置 → Cookie 管理」通过浏览器登录。线上 / Docker 部署请使用「导入 Cookie」：在电脑浏览器登录抖音主站或直播站，从开发者工具 Network 请求标头复制对应站点 Cookie 后保存。也可创建：

```env
DY_COOKIES='主站 Cookie，格式为 name=value; name2=value2'
DY_LIVE_COOKIES='直播站 Cookie，格式为 name=value; name2=value2'
```

### 常用环境变量

| 环境变量 | 作用 |
| --- | --- |
| `DOUYIN_GET_HOST` | Web 监听地址，默认 `127.0.0.1`。非本机地址必须配置访问密钥 |
| `DOUYIN_GET_PORT` | Web 端口，默认 `8000` |
| `DOUYIN_GET_ACCESS_KEY` | 控制台登录密码，同时兼容 Bearer API 认证；至少 16 个字符 |
| `DOUYIN_GET_PUBLIC_ORIGIN` | 对外访问来源，例如 `https://douyin.example.com`，不带路径 |
| `DOUYIN_GET_ALLOWED_HOSTS` | 额外允许的 Host，多个值用逗号分隔 |
| `DOUYIN_GET_FORCE_AUTH` | 设为 `1` 即使监听本机也强制认证 |
| `DOUYIN_GET_RUNTIME_ROOT` | 独立运行数据根目录 |
| `DOUYIN_GET_ENV_PATH` | 覆盖默认 `datas/secrets/.env` 路径 |
| `DOUYIN_GET_DISABLE_MEDIA_UPLOAD` | 设为 `1` 关闭媒体上传 |
| `DY_COOKIES` / `DY_LIVE_COOKIES` | 抖音主站 / 直播站 Cookie |

监听非本机地址，或设置 `DOUYIN_GET_FORCE_AUTH=1` 时，缺少有效访问密钥会拒绝启动。使用 Nginx、frp、Cloudflare Tunnel 等反代时，即使后端监听 `127.0.0.1` 也应设置强制认证。

「设置 → API 配置」支持 OpenAI 兼容、DashScope 和自定义提供商。直播云转写支持 DashScope `qwen-audio-3.0-asr-flash` 与小米 `MiMo-V2.5-ASR`。凭证只保存在本机，列表接口不会回显。

## 运行时数据

```text
datas/
├── Downloads/                    # single / user / search / deep / live 等默认输出
├── sqlite/douyin.db              # 采集数据与历史审计数据库
├── live_logs/                    # JSONL、轮转段与导出
├── transcribe/                   # 转写任务、草稿与工作流
├── asr_models/                   # faster-whisper / sherpa 模型缓存
└── secrets/.env                  # Cookie 与兼容密钥配置
```

## 相关文档

- [使用指南](./使用指南.md)：页面操作、导出、命令行与排障
- [1Panel 部署](./docs/1Panel部署.md)
- [服务器部署](./docs/服务器部署.md)
- [第三方媒体工具说明](./third_party/README.md)

## 第三方致谢

本仓库包含或依赖以下第三方材料，其权利归原作者所有：

- [`services/collect/douyin.js`](./services/collect/douyin.js)：抖音请求签名相关脚本
- [`static/Live.proto`](./static/Live.proto)：直播消息协议定义
- [`third_party/js`](./third_party/js)：直播签名脚本 `dy_live_sign.js`

使用这些文件时请同时遵守其原有声明与适用法律。

## 免责声明

本项目仅用于学习与研究。请遵守抖音平台服务条款、适用法律法规以及数据主体的授权要求。请勿将本工具用于未授权采集、侵犯隐私或其他违法用途。因使用本项目产生的后果由使用者自行承担。

## License

本项目基于 [MIT License](./LICENSE) 发布。Copyright (c) 2026 MLLLLLLLL。
