# Agent Deck

可自部署的中文 AI 助手，支持网页和终端。你可以让它查资料、写报告、整理文件、运行代码，也可以换一张身份卡，自定义名字、语气和外观。

## 能做什么

- **查资料**：搜索网页，或从[本地知识库](docs/KNOWLEDGE-BASE.md)检索原文并标注出处。知识库文档需自行添加。
- **管理版本**：用 Git 保存文档、方案和代码的阶段成果，比较改动、并行保留不同版本。恢复文件、推送远端等操作需网页审批。
- **运行代码**：支持 Python、JavaScript、C/C++ 和 Java。配置隔离执行后，可按账号授权访问 97 个精确匹配的 HTTPS 域名。
- **记住偏好**：[长期记忆](docs/MEMORY.md)默认关闭，由用户自行开启，支持关键词和向量检索。

## 快速开始

需要 Python 3.10+。以下命令适用于 Linux / macOS：

```bash
git clone https://github.com/ggxj-php/Agent-Deck.git
cd Agent-Deck
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

在 `.env` 中填写 `DEEPSEEK_API_KEY` 和 `TAFFY_ADMIN_PASSWORD`，然后运行 `python -m deck.web`，打开 <http://127.0.0.1:8000>。终端版运行 `python agent.py`。

**多人部署**：本地启动不等于已启用系统隔离。开放代码执行前，请先配置 [Linux systemd 隔离执行与 Git 审批](deploy/systemd/README.md)。

[国内镜像（Gitee）](https://gitee.com/ggxj-php/Agent-Deck) · [后台管理](docs/ADMIN.md) · [工具说明](docs/TOOLS.md) · [自定义身份卡](docs/CUSTOMIZE.md) · [MIT 许可](LICENSE)
