# 1Panel 部署云端直播转写

适用于已安装 1Panel 的 Ubuntu 服务器。在 Docker 内运行 Python 3.12、Node 和 ffmpeg；宿主机无需更换 Python。使用 1Panel 管理编排和 OpenResty 反向代理。

## 1. 准备代码和配置

在「文件」中，将发布包上传至 `/opt` 并解压，确认 `/opt/douyin-get/Dockerfile` 存在。首次部署前确认目标目录未被其他服务使用；更新时先保留旧目录和镜像。发布包不包含凭证和运行数据。

将 `/opt/douyin-get/packaging/1panel/server.env.example` 复制为 `/opt/douyin-get/server.env`。设置：

- `DOUYIN_GET_ACCESS_KEY`：登录页的访问密码，建议使用至少 32 字符的随机值；升级时可直接保留已有密钥。
- `DOUYIN_GET_PUBLIC_ORIGIN`：实际公网 HTTPS 地址，例如 `https://douyin.example.com`，不带路径；用于 Docker 反代下的登录 Cookie 和同源校验。
- `DOUYIN_GET_ALLOWED_HOSTS`：实际用于该项目的域名，多个用逗号分隔；直接用 IP 验收时可填写 `<YOUR_SERVER_IP>` 或文档示例地址 `203.0.113.10`。

环境文件权限设为 `600`。也可通过 1Panel 的服务器终端执行下面的首次配置；只在 `server.env` 尚不存在时执行，命令不会输出密钥：

```bash
cd /opt/douyin-get
test ! -e server.env && (umask 077; cp packaging/1panel/server.env.example server.env; key=$(openssl rand -hex 32); sed -i "s/^DOUYIN_GET_ACCESS_KEY=$/DOUYIN_GET_ACCESS_KEY=$key/" server.env)
```

不要将 Cookie、API Key 或访问密钥写入 Dockerfile、编排文本或代码仓库。Cookie 和云端 API Profile 在应用上线后通过 Web 配置页管理。

Cookie 使用「设置 → Cookie 管理 → 导入 Cookie」：先在电脑浏览器登录抖音主站 / 直播站，再从开发者工具「网络」中的对应站点请求标头复制 Cookie 完整值，粘贴到相应输入框保存。可只填写需要的站点，空项保留已有配置；保存到 runtime 卷并同步当前服务，后续采集无需重启。Docker 环境没有交互式浏览器，不能使用本机浏览器登录；「刷新状态」只查询配置情况，实际登录有效性以采集结果为准。

## 2. 创建编排

在 1Panel「容器 → 编排」创建名为 `douyin-get` 的编排，使用 `/opt/douyin-get/packaging/1panel/compose.yml` 的内容。构建目录和环境文件均使用绝对路径，不受面板保存编排文件的位置影响。

首次构建需要下载官方 Python/Node 镜像、系统依赖及已锁定的 Python 依赖。构建后查看容器日志，确认应用启动完成；容器状态应变为 healthy。

服务只映射宿主机 `127.0.0.1:18080`。创建前检查该端口未被占用；需要改动时修改编排中的映射端口，并同步修改反代目标。数据保存在该编排的 `runtime` Docker 存储卷，代码和容器更新后继续复用它。存储卷首次挂载时继承镜像内目录的 UID 10001 和权限 700，应用以普通用户运行。

单 worker、强制认证、300 秒停止宽限、云端识别、禁用浏览器媒体上传已固定在编排中；不预下载模型。10 路只是监听创建上限，仍需在服务器实际验收并发能力。

## 3. 反向代理与 HTTPS

在「网站」创建一个专门用于本项目的「反向代理」网站，代理地址填 `http://127.0.0.1:18080`。域名加入前述 `DOUYIN_GET_ALLOWED_HOSTS` 后重建/更新本项目容器，使环境配置生效。保持已有网站的域名、配置与端口。

确认 OpenResty 使用能够访问宿主机回环端口的网络配置；1Panel 默认 OpenResty 的 host 网络通常支持上述地址，如现有实例调整了网络应先检查。选择对应的已有可信证书并开启 HTTPS。

在该站点的代理 `location /` 配置中保留认证头，并添加以下流式与超时设置，再通过面板配置检查：

```nginx
proxy_set_header Authorization $http_authorization;
proxy_buffering off;
proxy_request_buffering off;
proxy_read_timeout 300s;
proxy_send_timeout 300s;
proxy_next_upstream off;
```

通过 HTTPS 域名访问 Web 页面并输入访问密钥。公网只需使用该网站已有的 HTTPS 入口，后端 18080 继续仅绑定本机。

未登录只显示身份验证页；登录后才显示控制台。会话有效期 12 小时，右上角可退出，服务重启或更换密码后需重新登录。密码不会保存到浏览器的 localStorage/sessionStorage；自动化脚本仍可使用原 Bearer 密钥。单个来源每分钟最多尝试登录 5 次，密码正确后重置计数。当前会话和限速保存在单 worker 内存中，保持现有单 worker 配置。

## 4. 验收与维护

可在本项目容器终端运行 `python scripts/server-smoke.py`。脚本读取容器环境中的密钥并检查真实接口，不创建直播、不调用付费识别、不打印凭证。

先添加 1 路真实直播，选择云端 API Profile 并关闭视频录制。验证文字增长、手动停止、自然下播、文稿下载、临时音频回收；再逐步提高并发，观察成功/静音/失败/丢弃/未完成计数。长时间运行和停止收尾参考 [服务器部署中的真实直播验收](./服务器部署.md)。

更新前通过 1Panel 停止本项目容器并等待收尾，备份 `runtime` 卷和原镜像。更新代码后重新构建并运行同一编排，保留其名称和存储卷；验收失败时使用保留的旧镜像回滚。不要删除存储卷或执行带 `--volumes` 的编排清理。

1Panel 官方说明支持 [编排模板与环境文件](https://proxy.1panel.cn/docs/v2/user_manual/containers/compose_template/) 和 [创建反向代理网站](https://proxy.1panel.cn/docs/v2/user_manual/websites/website_create/)。
