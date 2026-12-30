# API contract

English · [简体中文](README.zh-CN.md)

Changes go through a pull request, and both the backend and iOS sides confirm them. Read [the design](../design.md) first.

- [account-service.yaml](account-service.yaml): the account service.
- [app-integration.yaml](app-integration.yaml): what each app backend adds.

Errors are always `{"code", "params", "detail"}`. The app decides what to do from `code` and shows its own text. `detail` is for debugging only. A 429 includes `Retry-After`, and the same number of seconds is in `params.retry_after`. Ignore fields you do not know. Times are UTC with a `Z`.
