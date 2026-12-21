# QNX 审查

## 必查清单

- **同步消息（`MsgSend` / `MsgReceive` / `MsgReply`）**：检查发送与等待回复阶段的锁持有情况（禁止持互斥锁阻塞在跨进程 `MsgSend` 上）、超时处理及服务端退出/重启后的恢复。确认服务端每条分支都按约定 `MsgReply` 或 `MsgError`，并正确区分 pulse（`_IO_MSG` / `_PULSE_CODE_*`）与普通消息，防止消息长度不足或未回复导致客户端永久阻塞。
- **资源与通道生命周期**：核查 `ChannelCreate`、`ConnectAttach`、`shm_open`/`mmap` 及 resource manager（`resmgr_attach` / OCB / 属性结构）的释放、引用计数与退出顺序。对端失联或重启后，在途请求、失效 `coid` 和重新注册必须有确定处理。
- **构建变体与实时调度**：结合 `qcc` 工具链参数（`-V...`）、目标架构（ARM64/x86_64）与既有调用方核查返回值和 `errno` 处理、实时线程优先级反转（priority inheritance）以及超时/断连恢复测试覆盖。

## 不要报

- 在受控 `resmgr` 分发器里已知同步回复且单步仅内存读写的操作上空泛要求拆异步队列。
- 已有明确 `ConnectDetach` / `ChannelDestroy` RAII 包装且异常路径经过验证的包装器调用。
