# Alpaca Paper 交易台

纸面交易练习。一个网页提供总览、持仓、行情、下单、当前委托、历史订单、成交与流水、操作记录。BTC/USD 报价由后台持续订阅，页面切换时依然可见。学生和老师可以使用独立的登录账号，订单和持仓对应同一个 Alpaca Paper 账户，操作记录会标明登录用户。

## 第一条链路

浏览器通过 SSH 隧道访问服务器 `127.0.0.1:8080`。服务器验证会话，再用自己的环境文件访问 Alpaca Paper，或查询 SQLite。账户数据每 15 秒刷新，账户快照在启动、每 5 分钟和成功请求下单或撤单后保存。所有业务时间在页面同时展示 UTC 和北京时间，历史筛选按北京时间日期。

交易台仅提交 `AAPL`、`MSFT`、`SPY` 的 `limit` + `day` 订单，单笔最多 1 股及 1,000 美元，每个标的最多一笔未完成订单。预览带有 120 秒有效期，绑定用户及订单数据，确认仅能消费一次。交易操作失败时保留 Alpaca 状态及脱敏后的原文。连接结论不确定时保留该标的的提交占位，并提示按客户端订单号核对。

## 策略与人工确认

后台从 Alpaca US 获取 BTC/USD 报价及成交。页面的买一、卖一与最近成交分别标记数据时间。策略 A 统一用成交价计算 UTC 整点小时内的起点、最高价、回撤和涨幅。重连时先读该小时已发生的历史成交，再用收到的新成交判断。严格超过 0.25% 时生成买入 1,000 USD 的建议，严格超过 1% 时生成卖出当前 BTC 可用持仓 50% 的建议。每项规则每小时最多产生一条信号。

策略 B 按 Alpaca Paper 实际 BTC 成交 ID 去重。买入 BTC 生成卖出 ETH 建议，卖出 BTC 生成买入 ETH 建议。ETH 数量需要业务规则确认。两条策略的人工审批保存在数据库并记审计。股票交易台的委托白名单适用于下单和撤单，数字资产审批属于信号记录。

## 本地运行

需要 Python 3.12。新建环境后，安装依赖并复制 `.env.example` 成 `.env`。Paper 密钥仅填在自己机器的文件中。`APP_SECRET` 使用独立随机值，并在更新或回滚时保留。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m papertool generate-secret
python -m papertool create-user
python -m unittest discover -s tests -t . -v
python -m papertool
```

生成随机值后将它粘进 `.env` 的 `APP_SECRET`，再运行 `create-user`。登录 [本地控制台](http://127.0.0.1:8080) 后，用认证器扫描首次绑定二维码并输入动态码。密码在 SQLite 中保存哈希，TOTP 种子加密后保存。验收截图避开绑定二维码与登录页面。

在 Windows PowerShell 上用 `py -3.12 -m venv .venv` 创建环境，用 `& .\.venv\Scripts\python.exe` 替代每条命令的 `python`。离线测试注入假的 Alpaca 响应，使用临时 SQLite。

## GitHub 流程

私有仓库以 `main` 作为集成分支。首次推送基础提交后启用 `protect-main`，禁止删除和强推，合并必须走 PR，至少一位同学审批。每次在同一个代码 PR 中填写 [说明模板](templates/pr_body.md)，记录做了什么、文件、实测、回滚和 AI 协作，处理至少两条具体反馈后合并。合并后从 `main` 打验收标签 `v0.1.0`，推送标签。Git 历史和提交前文件清单都应检查凭据。

## 服务器部署

使用专门的 Ubuntu 练习服务器，先提交[服务器变更申请](templates/server_change.md)。容器使用宿主网络并在 `127.0.0.1` 监听，Compose 由 systemd 管理，容器内 Python 以 UID/GID `10001` 运行。运行数据目录 `data/` 挂载到容器，以便重启或更换镜像后继续访问历史。

1. 在服务器安装 Docker Engine、Compose V2 和 Git，创建系统用户 `papertool` 作为 Git 读取用户。为私有仓库配置只读 GitHub Deploy Key。准备 `/opt/papertool`，由该用户克隆仓库和检出已审核标签。
2. 在服务器安全配置 `/etc/papertool.env`，权限设为 `600`。变量参考 `.env.example`。创建 `/opt/papertool/data` 并让 UID/GID `10001` 可读写。创建 `/etc/papertool-deploy.env`，写入 `PAPERTOOL_ENV_FILE=/etc/papertool.env` 和 `APP_VERSION=v0.1.0`。
3. 从目标标签的工作目录构建镜像，然后安装并启动服务。

```bash
cd /opt/papertool
sudo docker compose --env-file /etc/papertool-deploy.env build
sudo docker compose --env-file /etc/papertool-deploy.env run --rm --no-deps desk python -m papertool create-user
sudo install -m 644 deploy/papertool.service /etc/systemd/system/papertool.service
sudo systemctl daemon-reload
sudo systemctl enable --now papertool
curl --fail-with-body http://127.0.0.1:8080/api/health
```

4. 在 Windows PowerShell 手动执行下面的隧道命令，换成老师给的 SSH 参数及你的受限权限密钥路径。保持窗口打开，再在浏览器访问 [127.0.0.1:8080](http://127.0.0.1:8080)。

```powershell
ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 -i "本机的SSH私钥路径" 用户名@练习服务器
```

5. 记录服务开机状态、Git 标签和提交、`health`、容器运行状态。在服务器单独保存部署记录，由管理员记录变更编号、时间、验证结果和上一个标签。`docker stats --no-stream`、`free -m`、`df -h /` 可用于比较升级前后资源占用。

本机的 `health` 可在未登录时检查 Paper 模式、版本和上游连接。公网的 `health` 需要登录。

### 老师公网演示

在需要老师从外网登录时，于 `/etc/papertool-deploy.env` 设置 `PAPERTOOL_PUBLIC_IP`，配置公网入站 TCP 80 和 443，然后重建并重启交易台。80 用于证书校验和跳转，443 用于 HTTPS。应用端口 8080 仍只监听宿主机回环地址。Caddy 使用 Let's Encrypt 的短期 IP 证书，证书和续期状态保存在独立 Docker 卷。

```bash
sudo docker compose --env-file /etc/papertool-deploy.env -f deploy/compose.https.yaml up -d
sudo docker compose --env-file /etc/papertool-deploy.env run --rm --no-deps desk python -m papertool create-user
```

为老师创建独立的 Web 用户。从公网 HTTPS 入口输入用户名和密码后，可以扫描二维码，也可以点「显示手动设置密钥」在手机认证器里添加基于时间的账号。认证器每 30 秒更新一次六位动态码，首次验证通过后，密钥和二维码的接口停止返回该账号的设置数据。确认下单和撤单仍要先预览，再手动确认。

回滚到只支持 SSH 隧道的旧版前，先用相同的 Compose 参数执行 `stop` 停止 HTTPS 代理。保留证书卷和 SQLite 数据目录，恢复新版时可再次启动 HTTPS 代理。

## 更新与回滚

审核后推送新标签。服务端先记录旧标签，拉取新标签并校验提交号，检出标签并构建对应镜像。把 `/etc/papertool-deploy.env` 的 `APP_VERSION` 换成新标签，执行 `sudo systemctl restart papertool` 并核对 `health`。若失败，重新检出旧标签，把 `APP_VERSION` 改回旧值，利用保留的旧镜像重启。数据库保存在宿主的 `data/` 中，升级和回滚时保留该目录及环境文件。

## 演示清单

1. GitHub 展示受保护的 `main`、至少一次真实审批和带详细说明的代码 PR，并检查 Git 历史无真实密钥。
2. 打开网页用密码和动态码登录。总览对照 Paper 账户，权益曲线至少两个快照点。
3. 行情页展示 AAPL 买一卖一、30 日收盘曲线，以及跨页面可见的 BTC/USD 报价时间。
4. 预览一笔超过 1 股的订单。确认拒绝及审计，再预览并确认合法限价单，对照 Alpaca 订单号。
5. 预览并确认撤单，等待 Alpaca 最终状态。使用历史页筛选订单，审计页对照预览与确认记录。
6. 在服务器上展示 `git describe --tags --exact-match`、`systemctl status papertool`、`docker compose ps`、`health`。重启并切回上一个可用标签验证持久化，再恢复验收标签。
