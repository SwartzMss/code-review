# Android Native 审查

- 对照 Soong/NDK 配置的模块、架构、宏、链接库及 API 级别。追踪 `Android.bp` 属性变更是否影响 vendor/system、32/64 位或产品变体。
- 核查 Binder 同步调用的阻塞、重入和死亡通知后恢复。AIDL/HIDL 与 HAL 变更对照项目的接口版本、现有客户端、服务注册和启动失败路径。
- JNI 核查线程绑定、引用作用域、异常和回调清理。检查跨 ABI 的类型转换、对象布局与导出接口。
- 测试关注服务重启、客户端兼容及目标特有的构建分支。

[Android.bp 官方文档](https://source.android.com/docs/setup/reference/androidbp)
