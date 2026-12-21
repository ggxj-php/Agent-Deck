# 隔离执行与 Git 审批配置示例

以下示例适用于使用 systemd 的 Linux 主机，假设应用服务名为 `taffy-agent.service`。模板不含生产凭据、用户仓库或账号数据。

1. 确认系统安装 Git、Node.js、systemd-run，核对应用服务的执行权限及隔离 UID 范围。创建仅 root 可访问的持久目录 `/var/lib/taffyexec` 和 `/var/lib/taffyexec/git`（0700）。迁移已有实例时保留 UID 映射和仓库数据。
2. 将 `run-taffyexec.mount` 放入 `/etc/systemd/system/`。将 `95-execution.conf.example` 复制到 `/etc/systemd/system/taffy-agent.service.d/95-execution.conf`，把 `https://example.invalid` 换成实际 HTTPS 站点源地址，核对 Node.js 路径。
3. 运行 `systemctl daemon-reload`，在无任务运行时重启应用。服务依赖会拉起临时挂载；用 `findmnt /run/taffyexec` 确认是 64 MiB tmpfs。先验证隔离执行、受控出口和本地 Git。
4. 如需网页审批，确认站点地址和登录鉴权正确后，再将 `96-git-actions.conf.example` 复制到同一服务配置目录，去掉 `.example` 后缀，重新加载 systemd 并重启应用。审批开关不授予远端仓库写权限。
