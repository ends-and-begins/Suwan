# 苏晚 V2 P5 本机协调权交接

P5 本机试点沿用 P1 至 P4 的合成资料报告。两个独立控制进程和协调端使用同一台机器上的本地权限库。两名成员均在线时，当前协调者才能领取、续租、提交、取消和写入报告。少一名成员时，新的关键写入和交接请求都会等待双成员恢复。报告查询和已经校验的本地副本仍可用。

交接由管理员显式发起，使用当前协调者和代数。接手端开启服务前撤回上一协调进程留下的未完成租约。领取下一步会发放新的执行代数，旧租约无法提交。交接需要等待已经获准的写入完成。成员突然退出时，已经进入事务的写入可以完成，此后的写入必须重新通过许可检查。

## 本机验收

运行以下命令时使用本机已有的 Python 3.12 或更新版本和 OpenSSL。证据输出目录需为新目录。验收会生成临时证书和合成报告，协调端、控制成员和执行端各自运行在独立进程中。

```powershell
python -B scripts/acceptance_p5.py --openssl PATH_TO_OPENSSL --output ../research/p5-loopback
```

验收包括少一名控制成员时停写、恢复后续跑、显式交接后旧协调进程仍在线但写入被拒绝、新协调端拒绝旧租约，以及同一报告身份和最终摘要的核对。

## 手动运行

下面各命令均在项目目录运行。协调端证书需要匹配 `127.0.0.1`，执行端需要对应 CA 文件。控制目录和执行端目录各用一个新的本机路径。

```powershell
python -B scripts/lan_p5.py init --control-dir ../p5-private/control --owner a
python -B scripts/lan_p5.py witness --control-dir ../p5-private/control --member a
python -B scripts/lan_p5.py witness --control-dir ../p5-private/control --member b
```

分别开启两个成员终端，并保持运行。准备好两个成员后，另开终端配对执行节点，随后启动协调端。

```powershell
python -B scripts/lan_p5.py pair --control-dir ../p5-private/control --member a --epoch 1 --node worker-a --token-file ../p5-private/worker-a.token
python -B scripts/lan_p5.py serve --control-dir ../p5-private/control --member a --epoch 1 --cert-file ../p5-private/server.pem --key-file ../p5-private/server-key.pem --port 8744
```

协调端输入 `start` 获得报告任务 ID。用 `status` 查询任务和权限状态。输入 `events` 检查事件，若 `has_more` 为真，再输入 `events 序号`，将序号替换为返回的 `next_after`。

把下面的 `REPORT_ID` 替换为该 ID，启动已配对的执行进程。连接成功后可用 `claim` 领取、`complete` 提交、`restore` 查看报告副本。输入 `drain` 停止领取新步骤，已持有的步骤可以先提交。排空期间查询状态会向协调端核对旧租约。强制结束时，其他合格执行端在旧租约失效后可以接续。

```powershell
python -B scripts/lan_p5.py worker --data-dir ../p5-private/worker-a --port 8744 --node worker-a --task REPORT_ID --token-file ../p5-private/worker-a.token --ca-file ../p5-private/ca.pem
```

保持两个控制终端在线，管理员先核对当前代数，然后交接。旧协调端可以保留，便于观察其写入被拒绝。新协调端使用新代数和不同端口启动，执行进程再连接新端口。

```powershell
python -B scripts/lan_p5.py status --control-dir ../p5-private/control
python -B scripts/lan_p5.py transfer --control-dir ../p5-private/control --member a --epoch 1 --to b
python -B scripts/lan_p5.py serve --control-dir ../p5-private/control --member b --epoch 2 --cert-file ../p5-private/server.pem --key-file ../p5-private/server-key.pem --port 8745
```

## 当前边界

这一阶段先保住单机可核对的协调权变更和副作用入口。权限库和任务库只放在同一可信主机的本地文件系统，不用共享盘跨主机打开。控制成员的进程退出用于验证单成员不可用，跨主机网络分区、三台独立控制节点的自动接管和远程实例编排需要单独验收。外部工具或真实模型的未知执行结果仍按原任务规则核实。P4 的真机关机与休眠测试也仍待现场验证。

试点使用单独目录。回到 P4 时使用已备份的 P4 数据及原启动命令，保留 P5 试点的权限历史和任务证据。协调权转移后需要再交回原成员时，在两个成员均在线时执行一次新交接，继续递增代数。
