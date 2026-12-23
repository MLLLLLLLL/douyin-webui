# 本机 Docker 运行

在项目根目录执行：

```powershell
docker compose -f packaging/local/compose.yml up -d
```

访问 http://127.0.0.1:5098 。

- 下载文件：项目根目录的 `Downloads` 文件夹。
- 单条作品：`Downloads/single/media_datas`。
- 主页采集：`Downloads/user/media_datas`。
- Cookie、配置和数据库：`datas/docker-runtime`，其中 `container.env` 保存本机启动环境，请勿分享或提交。

网页的「服务器存储位置」留空即可使用上述默认目录。需要自定义时填写容器路径，例如 `/app/runtime/datas/Downloads/my_collection`，对应本地 `Downloads/my_collection`；不要填写 Windows 盘符路径。

停止服务（保留本地数据）：

```powershell
docker compose -f packaging/local/compose.yml down
```

