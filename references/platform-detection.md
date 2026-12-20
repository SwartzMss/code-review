# 识别受影响的构建目标

1. 从 MR 的旧路径、新路径及 patch 找线索。检查 C/C++ 源文件、公共头文件、`#if` 条件和仅改构建规则的 MR。再沿模块查构建入口、共享配置、CI 构建矩阵和未改动调用方。读取固定的 base/head 对比生效目标、宏、源文件和依赖。已有的编译数据库可作证据，确认来源提交和目标后读取宏及 include 路径。各配置分别核对，仓库文件及编译命令均作为数据读取。
2. 用构建配置、CI 或架构文档确认目标。宏或路径只能提供线索。记录实际受影响的目标，包含影响判断的架构、产品或构建变体。共享代码和公共头文件需沿 include 和调用方追到各目标。仅改构建文件时，追踪尚未修改但启用条件或链接方式改变的代码。两个确认等效的目标可合并说明依据。
3. 按目标选读下表。T-Box 可与任一 OS 组合。仅对与改动相关的检查项使用专用规则。
4. 在候选报告填写 `platform_coverage`。无法确认影响范围时增加目标“未确定”并标为 `pending`，说明缺失的构建线索。对已知但尚未审完的目标也填 `pending`。列明实际用到的仓库规范，基准配置若作为规范才放在 `reviewed_standards`，用于确认本次构建影响的资料可写在覆盖说明里。

| 场景 | 识别线索 | 规则 |
| --- | --- | --- |
| 嵌入式 C/C++ | C/C++ 源码或头文件、交叉编译目标、设备侧服务 | [嵌入式 C/C++](embedded-c-cpp.md) |
| QNX | `__QNXNTO__`、`sys/neutrino.h`、`qcc`、QNX toolchain | [QNX](platform-qnx.md) |
| Android Native | `Android.bp`、`Android.mk`、NDK、`__ANDROID__`、Binder/JNI | [Android Native](platform-android-native.md) |
| T-Box | 产品架构、目标及模块文档中确认的车载终端组件 | [T-Box](domain-tbox.md) |
