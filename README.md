# QuarkSave · 夸克影视自动转存

[English](README.en.md) · [AGPL-3.0](LICENSE)

专为影视视频资源自动转存而特化的轻量版夸克网盘工具，适用于电影、电视剧、动漫及其他持续更新的视频合集。

通过分享链接、保存目录、起始集数和更新日即可建立订阅。针对剧集自动识别集数，电影或其他无需按集筛选的资源可将起始集数设为 0。服务在指定时间窗口内检查新视频，并由夸克网盘完成云端转存。

本项目改自 [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save)，基于上游提交 [1c35e96](https://github.com/Cp0204/quark-auto-save/commit/1c35e969332e03980f60c34fc15b2467370bafb2) 重构，保留原项目的 AGPL-3.0 许可证及 Git 历史。感谢上游作者与贡献者。

## 主要优化

| 方面 | QuarkSave 的实现 |
| --- | --- |
| 资源占用 | Python 标准库、SQLite、原生 HTML/CSS/JS；运行时无额外 pip 依赖，无插件加载 |
| 订阅管理 | 按视频后缀和集数筛选，直接填写起始集数、更新日和检查时段 |
| 转存可靠性 | 单工作线程、持久化任务状态、有限退避重试、目标目录去重及异步结果核对 |
| 账号检查 | 管理页一键验证已保存的 Cookie，区分有效、失效与暂时无法判断 |
| 安全 | 独立登录、CSRF 防护、同源检查、Cookie 只写；推荐使用回环端口及 SSH 隧道 |
| 功能精简 | 移除签到、媒体库集成、文件重命名、资源搜索和外部推送；失败记录在管理页 |

### 实测资源占用

以下是同一台 Azure Linux 虚拟机（2 vCPU、842 MiB 内存）上的迁移实测，使用 Docker 内存统计。

| 指标 | 上游部署 | QuarkSave |
| --- | ---: | ---: |
| 空闲内存 | 35.23 MiB | 17.16 MiB（约减少 51%） |
| Docker 镜像大小 | 104.4 MB | 70.3 MB（约减少 33%） |

一次包含真实定时转存的运行中，新版容器的 cgroup 内存峰值为 49.67 MiB。具体占用取决于任务数量、文件目录规模和网络情况。

## Docker Compose 部署

镜像托管在 [GitHub Container Registry](https://github.com/KennyXiang/QuarkSave/pkgs/container/quarksave)，支持 Linux amd64 和 arm64。安装 Docker 和 Docker Compose 后，在普通用户终端执行以下命令即可获取部署配置。

```bash
mkdir -p quarksave
cd quarksave
curl -fsSLO https://raw.githubusercontent.com/KennyXiang/QuarkSave/main/compose.yaml
mkdir -m 700 -p data
printf 'QUARK_UID=%s\nQUARK_GID=%s\n' "$(id -u)" "$(id -g)" > .env
docker compose pull
docker compose run --rm quarksave python -m lite.init
docker compose up -d --wait
```

初始化仅需执行一次，交互设置管理员密码，默认用户名为 `admin`。如需其他时区，初始化命令可追加 `--timezone America/Los_Angeles`。镜像已包含时区数据库。配置和任务记录持久化在 `./data`，Compose 默认限制内存为 96 MiB、CPU 为 0.5 核。

如果部署在远程服务器，在本地终端建立 SSH 隧道。

```bash
ssh -N -L 5005:127.0.0.1:5005 user@your-server
```

打开 [http://127.0.0.1:5005](http://127.0.0.1:5005)，使用配置时设置的账号登录。在设置页保存自己的夸克网页 Cookie 并检查有效性，然后添加订阅。

## 让 AI 帮你安装

将下面这段提示词复制到具有终端权限的 AI 编程助手（例如 Codex），由它按官方部署文档操作。

> 请帮我部署 QuarkSave（<https://github.com/KennyXiang/QuarkSave>）。先检查目标机器与 Docker Compose 是否可用，阅读最新版 README 和 compose.yaml，使用 GHCR 镜像以及持久化数据目录。检测已有安装并保留其配置，首次安装使用交互式初始化。管理端口只绑定回环地址，远程通过 SSH 隧道访问。完成后检查容器健康状态和登录页，告诉我访问地址。需要设置密码或夸克 Cookie 时让我在本机终端或管理页面输入，避免把凭据写到聊天、命令历史或 GitHub。

## 使用说明

- 起始集数包含填写的那一集，填 0 可接收所有视频。支持数字开头、`S01E12`、`EP12`、`第十二话` 等常见命名。设置正数时，无法识别集数的视频会跳过。
- 检查分享链接指向的目录，外层仅有一个文件夹时也会检查该文件夹。多季或多画质资源建议直接订阅对应子目录。
- 转存保留文件名，已有同名视频会跳过。网络异常按退避间隔重试，提交记录保存在 SQLite 中。确认文件出现在目标目录后才计为成功。
- 若回执丢失，服务至少等待十分钟并核对目录至少两次，再补存仍缺少的文件。夸克接口没有幂等键，极端延迟仍可能造成重复转存。
- 请合理设置更新日和检查间隔，避免频繁访问夸克接口。仅转存自己有权访问和保存的内容。

## 从上游迁移

```bash
python3 -m lite.config /path/to/old/quark_config.json ./data/config.json
python3 -m ops.preview ./data/config.json
```

迁移器支持单个账号、部分明确的旧集数规则及可转换为单个时间窗口的 cron 表达式。遇到不支持的规则会中止，需要手动核对并在管理页重新配置。迁移前请备份原始配置，预检只读取分享及目标目录。

`data/config.json` 保存账号和订阅，`data/state.sqlite` 保存任务历史及恢复记录。请备份整个 `data` 目录，并妥善保护其中的凭据。更新时在原 Compose 目录执行 `docker compose pull && docker compose up -d --wait`。每次 `main` 更新通过测试后，GitHub Actions 自动发布 `latest` 和 `sha-<完整提交号>` 镜像标签。可在 `.env` 中设置 `QUARKSAVE_IMAGE=ghcr.io/kennyxiang/quarksave:sha-<提交号>` 以固定版本。仓库内 `ops/deploy.py` 是原个人部署使用的迁移和验收脚本，通用安装请参照上面的 Docker Compose 步骤。

## 开发与测试

```bash
python3 -m unittest discover -s tests -v
```

测试使用模拟夸克接口和本地 HTTP 服务。提交更新前建议运行测试，并以 Git 提交号标记部署镜像。

## 许可证与致谢

本项目以 [GNU Affero General Public License v3.0](LICENSE) 发布，保留上游 [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save) 的许可证、历史及来源信息。QuarkSave 是独立的社区衍生项目，夸克相关接口可能随时变化。
