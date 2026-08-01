# OC Kindergarten Hermes Plugin

Hermes Agent `v2026.7.30 / 0.19.1` 的独立 Kindergarten bridge beta。

插件只上报受控 lifecycle 状态、tool name、完成／中断布尔值与非敏感错误分类。默认不发送
prompt、用户消息、conversation history、tool args、tool result、原始异常、session ID 或
回复正文。只有用户在配对时显式使用 `--share-replies`，才会上报本地清洗并截断到 280 字的
最终回复气泡。

## 本地验证

```bash
python -m unittest discover -s tests -v
```

## 固定版本安装（beta 发布后）

Hermes `0.19.1` 的 `plugins install` 不能固定 Git ref。必须把发布仓库按固定 tag clone 到
当前 profile 的实际 plugin 目录，核对 commit 后再执行：

```bash
hermes plugins enable oc-kindergarten
hermes kindergarten pair YOUR-ONE-TIME-CODE --endpoint https://YOUR_HOST
hermes kindergarten status
hermes kindergarten doctor
```

不要把 pairing code、runtime credential、完整配置、完整日志或未遮挡截图发给他人。
