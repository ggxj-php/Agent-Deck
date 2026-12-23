# 安卓端工作单：切换会话时隔离待发送附件

- 日期：2026-12-23
- 对应服务端：按用户 + 会话隔离工作区
- 安卓基线：`feat/android-app`，提交 `26415101ea92185bea591e1edf6651c8d5cfaab4`（1.18.35 / vc54）
- 是否需要改 APP：**需要**，只改草稿状态，无需改动服务端 API。

## 问题与影响

安卓 Composer 的 `images`、`files` 与 `uploading` 存在组合内 `remember`，位于
`ChatScreen.kt` 的 `bottomBar` 中；切换会话时同一个 Composer 组合实例不会重建，
所以上一个会话选择、已上传的附件会继续留在输入框，之后发送可能被服务端绑定到新会话。
文件工具现在按会话隔离，服务端不会退回账号级目录；但客户端必须避免把 A 会话说一半的附件发给 B 会话。

服务端已经兼容当前客户端协议：`POST /api/uploads/file` 后返回文件 ID，`POST /api/chat`
继续通过 `session_id` + `files:[{id}]` 发送。服务端会校验会话归属并在发送时原子绑定到该会话。

## 涉及文件

- `android/app/src/main/java/com/agentdeck/app/ui/ChatScreen.kt`：Composer 调用处。
- `android/app/src/main/java/com/agentdeck/app/ui/components/Composer.kt`：图片/文件选择、上传和本地草稿状态。
- `android/app/src/main/java/com/agentdeck/app/ui/ChatViewModel.kt`：`ChatUiState.currentSessionId`、`send` 的会话捕获。
- `android/app/src/main/java/com/agentdeck/app/data/DeckApi.kt`：`uploadFile`（无需改接口）。

## 推荐实现

1. 在 `ChatScreen.kt` 用当前会话 id 作为 Composer 的组合键：
   ```kotlin
   key(state.currentSessionId) {
       Composer(
           busy = state.busy,
           persona = state.persona,
           palette = palette,
           onSend = { text, images, files -> viewModel.send(text, images, files) },
           onStop = viewModel::stop,
       )
   }
   ```
   切换会话、新建会话、删除当前会话后 `currentSessionId` 改变，旧草稿及上传 UI 自动销毁。
2. `Composer` 内为每次附件选择/上传增加递增的 `draftVersion`（或绑定当前 sessionId）。
   异步文件读取、`api.uploadFile` 返回后，若版本已变化则忽略结果；不要继续把返回值追加到 `files`。
   组合销毁时取消 `rememberCoroutineScope` 中的上传协程；版本检查仍要保留，防止取消传播延迟时污染新状态。
3. 切换会话不自动发送、不自动重试上传；旧会话上传失败不显示到新会话。已上传到暂存区但未发送的文件由服务端 TTL 清理，客户端不需要删除接口。
4. 会话标题点击、新建会话、删除当前会话走同一 `currentSessionId` 变化路径；若存在“发送前自动创建会话”，发送时应固定捕获 `sessionId`，不要把旧草稿借给新的会话 id。

## 验收

1. 会话 A 选择两张图片和一个普通文件，未发送，切到 B：B 输入区为空，没有 A 的图片或文件名。
2. 在 A 选择文件，上传接口故意延迟，期间切到 B；延迟响应返回后 B 仍为空，不能出现文件 chip。
3. 在 A 已上传但未发送的文件切到新会话：新会话为空；A 回来也不会自动带回（按当前交互允许清空草稿）。
4. 在 A 发送附件（无并发切会话）成功，服务端消息带附件标记，A 的 `read_file` 可读，B 的 `list_files/read_file` 不可见。
5. B 拿到 A 的附件 id 构造请求发送：服务端不绑定该文件、不向模型注入标记；客户端不得用旧 id 重试到 B。
6. 现有图片选择、普通文件上传、最多 6 个限制、20MB 错误提示保持正常。
7. 用同一账号的两个真实会话做回归；不要使用生产用户文件做测试，可用虚构附件。

## 发布注意

只随安卓新版本发布；不需要数据库迁移。服务端已上线时，旧版安卓仍可使用，但仍有“待发附件跨会话残留”的客户端问题，建议尽快发版修复。完成后请在工单回填 APK 版本/版本号与验收结果，服务端无需改动。
