# 苏晚 V2 P5 跨主机人工移交

人工移交可让另一台机器以更高代数继续同一份合成资料报告。源端停止接受新的关键写入后，才生成可导入的移交包。目标端验证包、迁移报告路径、落定工作区，再启用协调权。接手时撤回旧执行租约，报告 ID 和已提交步骤保持一致。

两个协调端各用自己的本地目录。按[本机协调权交接](v2-p5-authority-pilot.md)准备本机控制进程、协调进程、执行端与证书。首次封存源端时，两名源端控制成员需要在线。目标端需要自己的证书和执行端配对。

## 移交流程

在目标主机以新目录准备接收。命令返回可传给源主机的票据路径。用于激活的私有准备状态留在目标目录。

```powershell
python -B scripts/lan_p5.py prepare-handoff --control-dir ../target-control --owner b
```

以安全方式将目标端生成的 `handoff-ticket.json` 传给源端。在源主机上用当前协调成员和代数导出，新文件存放在控制目录之外。

```powershell
python -B scripts/lan_p5.py export-handoff --control-dir ../source-control --member a --epoch 1 --ticket-file ../handoff-ticket.json --output ../report-handoff.zip
```

源端返回 `source_retired` 后，已永久封存该控制目录。传递交付成功的 ZIP 文件。在目标主机导入，目标目录使用准备接收时的同一路径。

```powershell
python -B scripts/lan_p5.py import-handoff --control-dir ../target-control --bundle ../report-handoff.zip
```

以导入结果中的 `owner`、`epoch` 和 `task_id` 启动目标端的两个控制成员、协调端和执行端。目标端需要重新配对。移交包携带固定试点资料、报告状态、委派与副本。源端配对库、证书私钥和执行端本地目录均由各自设备保管。曾因输入缺失或变更而暂停的报告，在恢复原始输入后可用协调台的 `resume` 重新校验并继续。

## 中断恢复

| 中断位置 | 恢复操作 |
| --- | --- |
| 源端取快照失败 | 用 `status` 核对源端，修正存储问题后重新导出。未完成封存时，原协调权可以继续使用。 |
| 源端已封存，交付文件写出失败 | 使用同一张票据重试。程序可以确认同一路径上已发布的同一份包。遇到不同文件时改用新输出路径，保留原目录与封存记录。 |
| 目标端已放置工作区，协调权尚未启用 | 使用同一个包重新导入。程序核对工作区与包一致后完成启用。已启用的同一份移交会返回 `handoff_already_imported`，现有任务状态继续保留。 |

成功回复带有 `cleanup_pending` 时，发布或启用已经完成，暂存目录仍待清理。

封存后不可用封存前的备份启动原协调端。目标端的完整控制目录也不可复制成第二个活动协调端。人工移交依靠源端封存、目标端私有准备状态以及运营者管理本地副本。真实网络分区下的跨主机写入仲裁、三节点自动接管以及远程实例编排另行验证。

## 验收命令

使用现有 OpenSSL，通过两组彼此独立的本地进程验证封存、导出、导入、重新配对和报告接续。报告输出路径必须是新文件。

```powershell
python -B scripts/acceptance_p5_handoff.py local --openssl PATH_TO_OPENSSL --evidence ../p5-manual-handoff.json
```

验收脚本还支持 `prepare`、`export`、`resume` 分步运行，供 Windows 和 Linux 分别执行。证据记录两个平台、移交代数、租约代数、有效提交次数、报告 ID 与 SHA-256。
