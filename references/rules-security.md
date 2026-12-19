# 安全与权限规则（Security）

沿所有**不可信输入边界**（HTTP/RPC/GraphQL/CLI/MQ/Webhook/文件/环境变量/LLM 输出）追踪数据流向敏感汇聚点（Sink）。

## 必查清单
1. **认证与授权（最高优先级）**
   - 新增或修改的接口遗漏认证中间件或权限校验。
   - **IDOR / 越权访问**：只校验了“已登录”，没校验资源是否归属当前用户/租户（缺 `tenant_id` / `owner_id` 过滤）。
   - 管理员/内部端点暴露给普通角色，或批量操作端点只校验了主对象权限没校验关联对象。
2. **注入风险**
   - **SQL 注入**：字符串拼接/f-string 拼 SQL（包括 `ORDER BY`、列名、表名、`LIMIT` 动态拼接）。
   - **命令注入**：`shell=True`、`os.system`、拼接命令字符串传入 subprocess/exec；参数注入（以 `-` 开头的用户输入直接传给外部 CLI）。
   - **XSS / 模板注入 / 反序列化**：未转义 HTML 渲染（`dangerouslySetInnerHTML`、`v-html`、`innerHTML`）、`pickle.loads`/`yaml.load`（非 safe）、`eval`/`new Function`。
3. **路径穿越与文件操作**
   - 用户可控路径拼入文件读写、解压（Zip Slip）、上传或静态文件服务，未做规范化 `realpath` + 根目录前缀校验。
4. **SSRF 与外部请求**
   - 服务端请求用户提供的 URL，未限制协议（`file://`、`gopher://`）、内网网段（`127.0.0.0/8`、`169.254.169.254`、`10.0.0.0/8` 等）或重定向跳转。
5. **敏感信息与配置**
   - 硬编码 API Key、Token、私钥、数据库密码；将密钥/Cookie/PII 写入日志或错误堆栈。
   - 调试开关开启、CORS 通配符带凭证、关闭 TLS 证书校验（`verify=False` / `rejectUnauthorized: false`）。
   - 弱加密/弱随机数（用 MD5/SHA1 存密码、用 `random` 生成令牌或验证码）。
6. **AI / Agent 应用特有风险（如适用）**
   - 把不可信网页/代码/用户输入直接拼入拥有写文件/发请求/执行命令权限的 Agent 上下文中，且无工具白名单或人工确认。
   - 工具调用未校验路径边界、URL 域白名单或参数 schema。

## 不要报
- 纯本地测试夹具中的明显占位密码（如 `test-only-dummy`），除非被默认打包进生产配置。
- 已有严格白名单/参数化绑定保护且无绕过途径的代码。
