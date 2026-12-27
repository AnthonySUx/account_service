# 接口约定

[English](README.md) · 简体中文

要改只能通过 PR，后端和 iOS 两边都要确认。先看[设计](../design.zh-CN.md)。

- [account-service.yaml](account-service.yaml)：账号服务。
- [app-integration.yaml](app-integration.yaml)：每个 app 后端要加的接口。

错误的格式固定为 `{"code", "params", "detail"}`。app 按 `code` 决定怎么处理，并显示自己的文字，`detail` 只用来调试。返回 429 时带 `Retry-After`，`params.retry_after` 里是同样的秒数。遇到不认识的字段就忽略。时间都是带 `Z` 的 UTC。
