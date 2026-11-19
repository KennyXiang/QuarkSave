# 夸克追番

个人用的轻量动漫转存服务。订阅一条夸克分享链接，选择网盘目录、更新日和起始集数，服务在设定的时间窗口内检查新视频。转存由夸克完成，服务器只处理目录和任务元数据。管理页可查看结果、立即检查、修改订阅和更新 Cookie。

基于 [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save/tree/1c35e969332e03980f60c34fc15b2467370bafb2) 的夸克接口和现有个人配置重构，保留 AGPL-3.0 许可证。运行时使用 Python 标准库、SQLite 和本地静态文件。

## 使用

通过原有 SSH 端口转发连接，在浏览器打开 http://127.0.0.1:5005 ，使用原管理账号登录。首次登录请看「订阅」中每部动漫的更新日、保存目录和起始集数。「设置」中可以直接改开始时间、结束时间和间隔。时段按页面显示的时区执行，允许起止时间相同。

- 起始集数包含填写的那一集，填 0 会接收所有视频。可以识别数字开头、S01E12、EP12、第十二话等命名。设置了正数时，无法识别集数的视频会跳过。
- 默认检查链接指向的目录，若分享外层只有一个文件夹，会进入该文件夹。分享包含多季或多种画质时，订阅具体子目录链接可避免混入其他版本。保留原文件名，重复检查会跳过目标目录已有的同名视频。
- 每次只运行一个转存任务。网络错误按退避间隔重试。提交前会写入恢复记录，收到夸克任务编号后继续跟踪相同编号。确认写入目标目录后才计为成功。回执丢失时至少经过十分钟及两次目录核对，再补存缺少的文件。夸克接口没有幂等键，长时间不可见的已受理任务仍有重复风险。
- 管理页保留最近检查和异常信息，支持手动重试。Cookie 和管理凭据保存在服务器私有数据目录。更新 Cookie 时应使用同一个夸克账号。

## 后续更新

个人仓库为 `KennyXiang/QuarkSave`，本地 `main` 跟踪 `origin/main`。公开项目保留为 `upstream`，用于查阅和获取上游更新。

部署前先运行 `python3 -m unittest discover -s tests`，将通过测试的改动提交并推送到 `origin/main`。用 `git ls-remote origin refs/heads/main` 核对远端提交号，再用 `git archive <已核对的提交号>` 生成构建上下文，按同一提交号标记镜像。上线后运行 `python3 -m ops.deploy verify` 验证服务。生产 Cookie、管理凭据和订阅数据保存在服务器数据目录。

## 此次迁移

原容器为 `quark-auto-save`，新容器为 `quark-anime`。旧容器及其原配置单独保留。新版数据目录为服务器上的 `~/quark-anime/data`，包括 `config.json` 与 `state.sqlite`。最新生效窗口记录在配置的 `window` 字段，原 `crontab` 留作迁移核对。备份在 `~/quark-lite-backups`。

迁移器逐条识别本次部署用到的旧正则。遇到无法解释的规则会中止，以免放宽筛选。离线迁移、只读预检、部署验证分别使用以下入口，在服务器的 `~/quark-anime/release` 中运行。

```sh
python3 -m lite.config /path/to/original/quark_config.json /path/to/new/config.json
python3 -m ops.preview ../data/config.json
python3 -m ops.deploy verify
```

部署使用固定摘要的官方 Python Alpine 镜像，容器以普通 UID 运行，根文件系统只读，移除 Linux capabilities，管理端口只发布到 127.0.0.1。构建镜像后，`python3 -m ops.deploy stage` 在调度关闭的临时容器中验证迁移，`python3 -m ops.deploy activate` 切换到原端口并验证登录和配置。如果切换验证失败，脚本会重新启动原容器。

需要恢复到迁移前的版本时，在服务器执行以下命令。旧版读取其原有配置。切换后在新版编辑过的设置保存在新版数据目录，已转存的视频保留在夸克网盘。

```sh
cd ~/quark-anime/release
python3 -m ops.deploy rollback
```

本地回归验证使用 `python3 -m unittest discover -s tests`。测试仅使用模拟的夸克接口和本机 HTTP 回环服务。
