# third_party

## bin/（ffmpeg 静态构建，不入 git）

- 用途：为直播录制、语音转写等媒体处理功能提供完整的 ffmpeg + ffprobe。
- 安装方式：Linux/macOS 使用 https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz 的静态构建，解出 `ffmpeg` 与 `ffprobe`；Windows 使用 `ffmpeg.exe` / `ffprobe.exe`（例如 gyan.dev 构建），一并放入 `third_party/bin/`。
- `utils.ffmpeg.find_ffmpeg()` 的查找顺序：系统 PATH → `third_party/bin/ffmpeg.exe`（Windows）→ `third_party/bin/ffmpeg`。
- 注意：playwright 自带的 ffmpeg 是极简构建（无 ffprobe、不能解复用 mp4），**不能**用作回退。
- 系统已装 ffmpeg 时本目录可留空。
