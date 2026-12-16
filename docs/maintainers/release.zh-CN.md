# 发布 {#release}

Luma 可以直接分发给用户，无需克隆仓库。

## 统一源码验证 {#shared-source-validation}

拉取请求、Python 包发布和 Control 镜像发布使用同一套源码检查。安装 Python 测试依赖和控制台依赖后运行：

```bash
python -m pip install -e ".[test]"
npm ci
bash scripts/check-luma.sh
```

检查涵盖版本同步、生成的 CLI 参考、根目录下全部 `unittest` 测试、控制台行为测试、类型检查、构建和空白字符。修改 CLI 参数后，运行 `python scripts/generate-cli-reference.py` 并提交更新后的参考文档。这些检查验证源码和构建产物，不代表已验证线上集群。两个发布工作流还会在发布镜像或包之前，拒绝与包版本不匹配的发布标签。

源码 CI 还会在 PR 和 main 推送时，通过独立 Docker job 运行 `python scripts/check-observe-tempo.py --platform linux/amd64`。提交 observe 镜像或配置改动前应运行此检查：它覆盖空存储启动、打包后的 collector trace 管道，以及 Tempo 重启后的持久化查询，并清理自己的容器、卷和镜像标签。它独立于源码检查，不验证生产容量。Observe 镜像通过集群自己的部署流程构建，发布 Control/PyPI 不会升级已有 observe 栈。参见 [observe 升级](../../observe/README.md#upgrade-or-restore-a-previously-disabled-tempo)。

## 推荐发布流程 {#recommended-release}

1. 提交需要通过 `luma version` 区分的代码前，先更新包版本：

```bash
python scripts/bump-version.py
```

如果不适合递增补丁版本，可使用 `--minor`、`--major` 或 `--set 0.2.0`。只验证而不修改文件：

```bash
python scripts/bump-version.py --check
```

2. 将仓库推送到 GitHub。
3. 使用 GitHub Actions 构建并发布 Control API 镜像：

```bash
git push origin main
```

`Build Control Image` 工作流发布以下镜像：

- 从 `main` 发布 `ghcr.io/liutianjie/luma-control:latest`
- 从 `main` 发布 `ghcr.io/liutianjie/luma-control:main-<sha>`
- 从 `v*` 标签发布 `ghcr.io/liutianjie/luma-control:<tag>`
- 对任意分支或标签执行获授权的 `workflow_dispatch` 时，发布 `ghcr.io/liutianjie/luma-control:sha-<7-char-sha>`

此外，`.github/workflows/addon-images.yml`（`Build Addon Images`）在 `eye/**` 或 `observe/**` 发生变更并推送到 `main`、打 `v*` 标签或手动 `workflow_dispatch`（支持 `-f image=<name>` 单镜像发布）时，执行插件单元测试与一致性校验，并将 Luma 版本化官方插件的预构建镜像（`luma-eye`、`luma-eye-clickhouse` 以及全部 `luma-observe-*`，其中 `luma-observe-log-alerts` 为 `linux/amd64,linux/arm64` 多架构）发布到 GHCR。`luma-build-server` 与 `luma-build-runner` 则由 `.github/workflows/builder-release.yml` 统一发布多架构镜像，避免重复构建或架构漂移。

手动发布标签绑定具体提交，不会给功能分支添加 `latest`，也不会改变现有的 `main-*` 或发布标签渠道。候选引用推送后再运行工作流，并验证已完成运行的 `headSha` 与准备安装的提交一致：

```bash
BRANCH=<candidate-branch>
git fetch origin "$BRANCH"
FULL_SHA="$(git rev-parse "origin/$BRANCH^{commit}")"
SHORT_SHA="$(printf '%s' "$FULL_SHA" | cut -c1-7)"

gh workflow run control-image.yml --ref "$BRANCH"
gh run list --workflow control-image.yml --branch "$BRANCH" \
  --event workflow_dispatch --limit 5 \
  --json databaseId,headSha,status,conclusion

RUN_ID=<database-id-for-the-matching-head-sha>
gh run watch "$RUN_ID" --exit-status
test "$(gh run view "$RUN_ID" --json headSha --jq .headSha)" = "$FULL_SHA"
test "$(gh run view "$RUN_ID" --json conclusion --jq .conclusion)" = success

CONTROL_IMAGE="ghcr.io/liutianjie/luma-control:sha-$SHORT_SHA"
docker buildx imagetools inspect "$CONTROL_IMAGE"
```

不要只因某次运行最新就选择它；分支并发和重新运行会使这个判断失效。`workflow_dispatch` 可通过 `--ref` 指定非默认分支，但工作流本身必须已存在于仓库默认分支，供 GitHub Actions 使用。

## 候选 Manager 升级与回滚 {#candidate-manager-upgrade-and-rollback}

0.2.55 发布前除了统一源码门禁，还必须通过 `nomad-security` CI：实际验证 ACL/mTLS、两个 Docker 应用使用加密 Variables、跨应用访问被拒绝、旧作业/source/allocation 清理和网络包边界。这是隔离协议验证，不代表现网已升级。发布匹配的 CLI 和 Control 镜像后，升级控制面与全部节点 Agent，等待独立安全结果确认加密存储和任务身份完成。单副本应用可能有短暂重启窗口；使用加密备份前独立备份恢复键，禁止回退 schema 1 Control。详见 [Nomad 安全升级](../nomad-security.zh-CN.md)。

### 首次从 JSON 升级到 SQLite {#first-json-to-sqlite-upgrade}

首次使用 SQLite 的版本需要一个短暂的 Control 维护窗口。开始更新前，暂停新的部署和构建请求，等待正在运行的构建结束。记录当前 Control 任务定义与镜像、CLI 安装引用、入口基线，并对 `/opt/luma/control`、`/opt/luma/luma.yaml` 及[Control 存储](../control-storage.zh-CN.md)中说明的外部配置进行私密备份。

新版 CLI 在角色识别和镜像准备阶段只读取旧配置，不进行导入。预取 Control 镜像后，安装器仅停止 `luma-control` Nomad 任务，等待其分配实例确认终止。出现未知、丢失或仍在运行的实例、Nomad 查询失败或超时，都会中止导入。此次存储切换不会停止 Nomad、Traefik 或应用任务。

旧写入进程退出后，安装器在同级 `control-pre-sqlite-*` 目录保存私密检查点，包含最终旧状态、Control 任务定义及 Luma 配置。随后导入最新 JSON，仅合并安装字段，并以 `AutoRevert=false` 启动新版 Control。待完成切换标记会在更新失败重试时保留这一保护。全新安装及后续 SQLite 到 SQLite 的更新无需为迁移停止 Control；正常兼容更新保留自动回滚。

在执行上述受控更新之前，不要对仍在运行的旧 Manager 执行新的维护命令或手动调用 `load_state()`，这些入口可能初始化 SQLite。如果导入或启动失败，更新器不会自动重启写入 JSON 的镜像。修复报告的问题后，重试兼容版本。

**下方仅回滚任务的命令只适用于状态格式相同的版本之间。切换到 SQLite 后，绝不能直接回退到写入 JSON 的 Control。** 旧版本会读取已经冻结的 JSON，丢失后续状态变更。要恢复到 SQLite 之前的版本，先停止新 Control，单独保留其 SQLite 目录，再将检查点中的旧 `control` 目录及配套配置恢复到新目录。确认没有新写入进程运行后，让旧任务指向恢复后的状态（或替换已停止 Manager 的状态目录），安装已记录的旧 CLI，并运行保存的旧任务定义。这会恢复到检查点时刻，舍弃之后的 Control 变更；恢复客户端前，需要核对检查点之后发生的应用操作。如果必须保留后续变更，应优先使用修复后的 SQLite 兼容版本。

### 兼容版本升级 {#compatible-release-upgrades}

ACL/mTLS 启用是独立的兼容性边界。[Nomad 安全迁移](../nomad-security.zh-CN.md) 激活后，必须使用支持 ACL/mTLS 的 Control 和 CLI，旧匿名访问版本不能作为仅回滚任务的目标。宿主上的 Nomad CLI 操作通过 `sudo python -m luma.nomad_admin exec --` 加载限定角色凭据和 TLS 文件，避免把 token 放进命令参数。

CLI 源码归档和绑定提交的 Control 镜像应使用同一完整提交。`install-luma.sh` 的 `LUMA_INSTALL_REF` 支持完整的 40 位 Git 提交，因此 Manager 和集群更新无需依赖可变的分支名。修改 Manager 之前，在变更记录中保存当前 Nomad 任务版本和镜像：

```bash
PREVIOUS_JOB_VERSION="$(nomad job inspect -json luma-control | jq -er .Version)"
PREVIOUS_CONTROL_IMAGE="$(nomad job inspect -json luma-control | \
  jq -er '.TaskGroups[] | select(.Name == "luma-control") | .Tasks[] | select(.Name == "luma-control") | .Config.image')"
nomad job history -p luma-control
```

还应将已验证可用的 Git 安装引用（通常是当前发布标签）记录为 `PREVIOUS_INSTALL_REF`。然后在 Manager 上更新候选版本：

```bash
FULL_SHA=<verified-40-character-commit>
SHORT_SHA="$(printf '%s' "$FULL_SHA" | cut -c1-7)"
CONTROL_IMAGE="ghcr.io/liutianjie/luma-control:sha-$SHORT_SHA"

export LUMA_CONTROL_IMAGE="$CONTROL_IMAGE"
luma update manager --install-ref "$FULL_SHA" --domain luma.example.net

luma version --control-url https://luma.example.net
curl --fail --silent --show-error https://luma.example.net/v1/health
nomad job status luma-control
```

当前 Manager 更新流程保留 Control 状态和用户任务，但会协调防火墙 TCP 中继端口、带 `edge` 角色 Manager 上的 Traefik、watchdog、已安装配置与状态，以及 `luma-control` Nomad 任务；Docker 和业务应用保留既有配置。在可能断连的终端或隶属 `luma-node-agent.service` 的 Luma 终端中执行时，请使用 `luma update manager --detach`，让更新运行在独立的瞬态 systemd 单元中，并按需透传调用方的 `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` / `PIP_INDEX_URL`（`LUMA_PIP_INDEX_URL`）。应将其视为控制面维护变更，在更新后检查通过之前，保留上述变更前记录。

兼容升级使用 Nomad `AutoRevert`，但运维人员仍须验证公共健康端点和实际运行镜像。如果新 Control 实例不健康，立即恢复之前的 Nomad 任务：

```bash
nomad job revert luma-control "$PREVIOUS_JOB_VERSION"
nomad job status luma-control
curl --fail --silent --show-error https://luma.example.net/v1/health
```

首次回滚只恢复 Control 任务定义，不会恢复本地安装的 CLI。服务恢复后，将 CLI 和镜像一起恢复到记录的版本：

```bash
PREVIOUS_INSTALL_REF=<known-good-tag-or-40-character-commit>
export LUMA_CONTROL_IMAGE="$PREVIOUS_CONTROL_IMAGE"
luma update manager --install-ref "$PREVIOUS_INSTALL_REF" --domain luma.example.net
```

如果候选 CLI 本身无法执行回滚，先重新安装已知可用的 CLI，再重新刷新 Manager：

```bash
curl -fsSL https://raw.githubusercontent.com/LiuTianjie/luma/main/scripts/install-luma.sh | \
  LUMA_INSTALL_REF="$PREVIOUS_INSTALL_REF" sh
export LUMA_CONTROL_IMAGE="$PREVIOUS_CONTROL_IMAGE"
~/.local/bin/luma update manager --install-ref "$PREVIOUS_INSTALL_REF" \
  --domain luma.example.net
```

4. 为 `luma-infra` 项目完成一次 PyPI Trusted Publishing 配置：

- 所有者：`LiuTianjie`
- 仓库：`luma`
- 工作流：`pypi.yml`
- 环境：`pypi`

分发包名为 `luma-infra`；安装后的控制台命令仍为 `luma`。

5. 创建标签，发布带版本的镜像、GitHub 归档和 PyPI 包：

```bash
git tag v0.2.97
git push origin main --tags
```

`Publish Python Package` 工作流构建 wheel 和 sdist，运行 `twine check`，并通过 OIDC 使用 `pypa/gh-action-pypi-publish@release/v1` 发布。不要保存长期有效的 `PYPI_API_TOKEN` 密钥。

6. CI 用户使用以下方式安装：

```bash
python -m pip install "luma-infra==0.2.97"
```

交互式使用仍可采用：

```bash
export LUMA_INSTALL_REF=v0.2.97
curl -fsSL "https://raw.githubusercontent.com/LiuTianjie/luma/$LUMA_INSTALL_REF/scripts/install-luma.sh" -o /tmp/install-luma.sh && sh /tmp/install-luma.sh
```

安装器下载该标签的 GitHub 归档，在 `~/.local/share/luma/releases/` 下准备隔离运行环境，安装 Python 包，写入 `~/.local/bin/luma`，并在需要时将 `~/.local/bin` 加入用户的 shell 配置。

### 从控制台升级已发布版本 {#roll-out-a-published-release-from-dashboard}

包发布和 Control 镜像工作流均成功后，打开控制台 → 设置 → 系统维护。使用不可变标签作为发布引用，并选择相同标签的 Control 镜像。支持的操作顺序是：

1. 记录公共路由基线；
2. 确认更新 Control；已声明的 Builder 首先通过受管出口代理将外部镜像复制到内部镜像仓库，并验证摘要；
3. 镜像准备成功后，由页面启动 Manager 更新并自动重新连接；
4. 验证更新后的自动路由检查结果；
5. 仅更新报告的 agent 版本与目标版本不同的非 Manager 节点；
6. 在同一页面重试失败或中断的镜像、Manager 或节点操作。

Control 持久化镜像准备和集群操作。镜像准备使用 Builder 的 `control-image-mirror-v1` 能力及配置的 `registryHost` / `pushHost`，代理不会暴露给浏览器。Manager 更新运行于独立的瞬态 systemd 单元（在配置了出站代理时通过 `start-manager-update` 自动透传 Manager 的 egress proxy），因此刷新 Manager 节点 agent 不会终止由它启动的更新。只有安装器执行完毕，且新心跳报告目标发布版本后，集群节点才被视为更新成功。CLI 更新命令（`luma update manager --detach`）保留用于应急和首次接入；常规发布无需使用。

用户可以卸载本地 CLI：

```bash
curl -fsSL https://raw.githubusercontent.com/LiuTianjie/luma/main/scripts/uninstall-luma.sh | sh
```

使用 `--purge` 同时删除本地配置和登录上下文：

```bash
curl -fsSL https://raw.githubusercontent.com/LiuTianjie/luma/main/scripts/uninstall-luma.sh | sh -s -- --purge
```

卸载脚本只处理本机 CLI，不会移除服务器运行组件，例如 Docker、Nomad、Traefik、Luma Control、已部署服务或 `/opt/luma`。

默认 Control 镜像为 `ghcr.io/liutianjie/luma-control:latest`。若要完全固定初始化版本，请在初始化 Manager 前，在 `luma.yaml` 中设置：

```yaml
defaults:
  images:
    lumaControl: ghcr.io/liutianjie/luma-control:v0.2.97
```

## 最新版本渠道 {#latest-channel}

早期测试可以安装 `main`：

```bash
curl -fsSL https://raw.githubusercontent.com/LiuTianjie/luma/main/scripts/install-luma.sh | sh
```

这种方式方便，但可复现性弱于标签。正式使用应优先选择版本标签。

CI 应优先使用固定版本的 PyPI 包：

```bash
python -m pip install "luma-infra==0.2.97"
```

## 自定义托管地址或派生仓库 {#custom-host-or-fork}

代码托管于其他位置时，可使用以下环境变量：

```bash
curl -fsSL https://example.com/install-luma.sh | \
  LUMA_REPO_URL=https://github.com/acme/luma \
  LUMA_INSTALL_REF=v0.2.97 \
  sh
```

使用 `LUMA_ARCHIVE_URL` 可完全绕过 GitHub 归档 URL 约定。

## PyPI 包检查 {#pypi-package-checks}

创建标签之前，在本地验证包：

```bash
rm -rf dist
python -m pip install --upgrade build twine
python -m build
python -m twine check dist/*
python -m venv /tmp/luma-package-test
. /tmp/luma-package-test/bin/activate
python -m pip install dist/*.whl
luma version --local
```

包中包含运行时 stack 模板和控制台静态资源。一行安装命令仍可用于本地预检、创建 venv 和配置 PATH。Linux DNS 修复等主机级变更由 Manager 初始化或节点加入流程负责，单独安装 CLI 不会执行这些变更。

## 独立 builder 发版 {#independent-builder-release}

`builder/` 包与 Luma/Control 独立维护版本。发版流程运行 builder 测试，将多架构服务端和 runner 镜像发布到 GHCR，并在 GitHub Release 附上 wheel、sdist 和 SHA256SUMS；不会部署服务，也不会发布到 PyPI。

```bash
python scripts/bump-builder-version.py
python scripts/bump-builder-version.py --check
# Commit the prepared sources before tagging.
git tag builder-v0.2.76
git push origin main builder-v0.2.76
```

`Publish Builder` 流程是 `ghcr.io/liutianjie/luma-build-server` 与 `ghcr.io/liutianjie/luma-build-runner`（均为 `linux/amd64,linux/arm64` 多架构）的唯一发布入口：推送 `builder-v0.2.76` tag 时产出 `ghcr.io/liutianjie/luma-build-server:v0.2.76`、`ghcr.io/liutianjie/luma-build-runner:v0.2.76` 及 `:latest` 与 GitHub Release 发行包；`main` 分支修改 `builder/**` 或 canonical runner 文件时自动更新多架构 `:latest`，不与 Luma `v*` 标签冲突。Luma 继续使用自己的 `vX.Y.Z` tag、PyPI 包和 Control 镜像流程。分别发布并验证后，由操作员先升级 Control/CLI，再部署 builder。Runner join 依赖新版 builder API；旧 runner 进程也需要升级 CLI 或镜像，才能在服务端删除后自动退出。
