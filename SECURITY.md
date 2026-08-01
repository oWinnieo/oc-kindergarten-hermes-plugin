# Security

- Credential 只保存在当前 Hermes profile 的 `kindergarten/connection.json`，权限为 `0600`。
- 安装实例 ID 位于 installation home；profile identity、credential、outbox 和状态均按 profile
  隔离。
- Hook callback 接受 `**kwargs`，但只读取白名单字段；不会序列化完整 hook context。
- 网络发送在 daemon worker 中串行执行；hook 本身不做 HTTP 请求。
- stdout、stderr、status、doctor、delivery state 和 outbox 都不得包含 token。
- 发现 credential 泄露时，应在主人页面归档／撤销对应 Agent，并重新配对。

安全问题请通过仓库的私密安全报告渠道提交，不要在公开 issue 附带 token、配对码、聊天内容
或完整日志。
