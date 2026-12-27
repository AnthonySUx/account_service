<div align="center">

# Account Service

**Stock Manager 和 Pet Manager 共用的账号，不属于其中任何一个。**

[English](README.md) · 简体中文

</div>

[Stock Manager](https://github.com/AnthonySUx/stock_manager) 和 [Pet Manager](https://github.com/AnthonySUx/pet_manager) 共用的登录服务。目前在设计阶段，还没有可以安装的版本。

## 目标

- **每个 app 都能单独运行**：一个 app 停了，另一个照常使用，也能登录。
- **不会被迫登出**：这个服务宕机时，已登录的人照常使用两个 app。
- **密码不离开手机**：app 的后端收不到密码，也收不到由密码算出的密钥。
- **可以自己部署**：整套都能装在自己的服务器上，账号和数据都是自己的。

## 功能

- **账号**：注册、登录、验证邮箱。
- **密码和邮箱**：修改或重设密码，更换邮箱。
- **全部登出**：一次登出两个 app 的所有设备。
- **密码确认**：在 app 里做移除成员这类重要操作前，先确认密码。
- **注销账号**：两个 app 都会登出，再各自清理数据。
