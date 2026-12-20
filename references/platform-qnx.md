# QNX 审查

- 沿 `MsgSend` 等同步 IPC 检查发送及等待回复阶段，核查锁内调用、超时与服务端退出后的恢复。确认服务端每条路径按约定回复或转交，并正确区分 pulse 和普通消息。
- 核查 channel、connection、共享内存及 resource manager 上下文的释放与退出顺序。重启后在途请求、失效连接和重新注册均需有确定处理。
- 对照项目 SDP、目标架构与构建变体，核查实时线程优先级、资源竞争和所用 API 的返回值约定。检查服务停止、对端失联及超时的测试覆盖。

[QNX MsgSend 文档](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/m/msgsend.html)
