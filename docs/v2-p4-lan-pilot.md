# 苏晚 V2 P4 局域网报告试点

P4 试点沿用 P3 的固定合成资料和检查点流程。协调端和执行端通过显式地址建立 HTTPS 连接，并分别使用自己的数据目录。协调端控制任务领取、续租和结果提交。配对由协调端管理员操作，执行端验证协调端证书后使用本机凭据加入。

## 环境准备

- 协调端准备一个与监听 IP 匹配的 PEM 证书和私钥。执行端准备信任该证书的 CA 文件。专用自签名测试证书也可作为试点的信任文件。
- 将下文的 `192.168.1.10` 替换为协调端实际的局域网地址。监听一个明确的地址，选择两台设备之间可访问的端口。
- 每台设备先在项目目录外创建自己的 `p4-private` 目录。把数据、证书私钥和配对凭据放在其中。每个进程使用独立的数据目录，分别保管凭据。

## 协调端

在项目目录执行下列命令，为两台执行实例在各自文件中签发配对凭据。默认有效期为 15 分钟。同一节点重新配对会替换原凭据。

新凭据文件成功交付后才会激活并开始计时。输出文件已存在时，命令会保留原文件。签发与校验共用保存在配对库中的时间基准，协调端已确认过期的凭据即使遇到时钟回拨也会保持失效。

```text
python -B scripts/lan_p4.py pair --data-dir ../p4-private/coordinator --node worker-a --token-file ../p4-private/worker-a.token
python -B scripts/lan_p4.py pair --data-dir ../p4-private/coordinator --node worker-b --token-file ../p4-private/worker-b.token
python -B scripts/lan_p4.py serve --data-dir ../p4-private/coordinator --bind 192.168.1.10 --cert-file ../p4-private/coordinator.pem --key-file ../p4-private/coordinator-key.pem
```

在协调端控制台输入 `start`，记录返回的 `task_id`。可以用 `status` 查报告、用 `events` 查看已提交步骤，或用 `cancel` 取消原任务。输入 `quit` 结束进程。

取消已生效但执行队列仍在等待清理时，控制台会显示 `delegation_cleanup: pending`。协调端会重试清理，重启后也会补做。取消后的报告直接拒绝新的步骤领取。

撤销时另开协调端终端，执行下列命令。成功后该节点的旧凭据失效。其未完成的租约按原期限到期，之后可由其他合格节点领取。

```text
python -B scripts/lan_p4.py revoke --data-dir ../p4-private/coordinator --node worker-a
```

## 执行端

下面在 worker-a 所在设备运行。把 `REPORT_ID` 换成协调端返回的报告 ID，把 `ca.pem` 指向该协调端证书对应的信任文件。另一个执行实例用 `worker-b`、自己的配对文件和自己的目录重复此操作。

```text
python -B scripts/lan_p4.py worker --data-dir ../p4-private/worker-a --host 192.168.1.10 --node worker-a --task REPORT_ID --ca-file ../p4-private/ca.pem --token-file ../p4-private/worker-a.token
```

执行端输入 `claim` 会同步历史、拉取必要对象并尝试领取当前步骤。随后输入 `complete` 提交这一步。两条命令分开，便于在检查点和租约之间验证关机、撤销和断线。完成全部步骤后，输入 `restore` 下载和校验最终报告。可用 `status` 查看进度，`sync` 尝试重新同步，`quit` 结束进程。

协调端暂时离线时，先启动的执行端会显示等待并自动重连。领取新步骤时会先核对旧租约或未确认的提交。执行端已下载完整报告时，可以离线运行 `restore` 重新导出。缺少已提交的报告记录或校验合格的内容时，需要和协调端同步。协调端的本地报告被修改后，状态会标记内容已变化，已验证副本仍然可以还原。

## 本机复验和真机交接

`scripts/acceptance_p4.py` 使用临时证书、合成资料与三个独立进程复验 HTTPS 配对、过期与撤销、同报告接续、产物摘要和协调端重启。运行时传入本机 OpenSSL 可执行文件与新的证据目录。

```text
python -B scripts/acceptance_p4.py --openssl PATH_TO_OPENSSL --output ../research/p4-loopback
```

本机结果适用于协议和流程回归。Windows/Linux 兼容性和两台独立物理设备的关机、休眠、重连需各自保留现场记录。执行节点交接期间由同一个协调端保留执行权。
