# Android Native 审查

## 必查清单

- **Soong / NDK 构建变体**：对照 `Android.bp` / `Android.mk` 的模块属性、架构、`vendor`/`system` 分区隔离、宏定义、链接库及 `min_sdk_version` / API 级别。追踪 `Android.bp` 变更是否影响 32/64 位 ABI、APEX 或特定产品变体。
- **Binder / AIDL / HIDL 契约与生命周期**：核查同步 Binder 调用的阻塞、锁内同步跨进程调用（易引发系统级死锁或优先级反转）、`onTransact` 重入、`linkToDeath` 死亡通知注销与重启后重连。接口变更需对照稳定 AIDL/HIDL 版本兼容性、未改动客户端以及服务启动失败路径。
- **JNI 边界安全**：核查跨线程调用 `AttachCurrentThread`/`DetachCurrentThread` 配对、局部引用溢出（循环内未 `DeleteLocalRef`）、未清除 Pending Exception（`ExceptionCheck`）后继续调用 JNI 函数，以及 Native 回调持有的 `jobject` 全局引用在销毁时未释放。

## 不要报

- 仅用于 `vendor` 分区且在 `Android.bp` 中明确声明 `vendor: true` 的模块未对 `system` 分区暴露符号（除非本次改动改错了可见性或跨分区依赖）。
- 稳健的 `sp<T>` / `wp<T>` / `ScopedLocalRef` 等已完整托管生命周期的正常局部使用。
