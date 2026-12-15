# 桌面报告节点试用

项目默认使用本机执行。开启节点模式后，桌面仍保存原报告任务、预算、模型确认和最终报告。获准的执行端只缓存并核验本次任务的检查点和资料，提交带租约的输入校验回执。协调端确认回执后，使用本机配置的模型生成内容。执行端不需要模型密钥。

## 配置节点

1. 在协调端准备与监听地址匹配的证书和私钥，以及独立的配对目录。执行端需要与该证书对应的 CA 文件。仅在可信局域网使用明确的监听地址。
2. 在苏晚的 `v2` 数据目录创建 `report-nodes.json`。所有路径使用绝对路径，配置有效后在下次启动的资料窗口显示设备选项。

```json
{
  "bind": "127.0.0.1",
  "port": 8744,
  "pairing_dir": "C:/SuwanPrivate/pairing",
  "cert": "C:/SuwanPrivate/tls/server.pem",
  "key": "C:/SuwanPrivate/tls/server-key.pem",
  "nodes": ["worker-a", "worker-b"]
}
```

3. 从源码运行时，在终端把 `src` 放入 `PYTHONPATH`。使用现有配对机制为每个执行端签发短期凭据，再通过受控渠道交付。

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
python -m suwan.tasks.report_node pair --data-dir C:/SuwanPrivate/pairing --node worker-a --token-file C:/SuwanPrivate/worker-a.token
```

4. 在桌面保存报告，选择接收该任务的设备并确认资料和模型用途。留空即本机执行。点击「复制任务 ID」，执行端用该 ID 加入并领取报告。

```powershell
python -m suwan.tasks.report_node work --data-dir C:/SuwanWorker --node worker-a --host 127.0.0.1 --port 8744 --task REPORT_ID --ca-file C:/SuwanWorker/ca.pem --token-file C:/SuwanWorker/worker-a.token
```

Linux 或 Android 上使用相同的模块入口和各自的本地路径。完成报告后，执行端对照摘要保存副本，协调端仍可以在桌面打开原报告。待领取副本的连接在启动下一份报告、撤回当前来源或关闭苏晚时结束。已保存在执行端的文件由设备所有者管理。

## 中断和回退

旧租约到期后，另一获准且仍配对的节点可核验同一步骤。模型请求和结果核对沿用本机调用账本。等待达到上限后任务暂停，可以重新确认设备或改为本机继续。对外调用结果未知时须先明确确认重试。撤销配对后该设备的后续请求被拒绝。

```powershell
python -m suwan.tasks.report_node revoke --data-dir C:/SuwanPrivate/pairing --node worker-a
```
