package com.agentdeck.app.ui

import androidx.compose.foundation.Image
import androidx.compose.ui.graphics.asImageBitmap

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.agentdeck.app.BuildConfig
import com.agentdeck.app.ui.components.DeckAvatar
import com.agentdeck.app.ui.theme.DeckPalette
import com.agentdeck.app.ui.theme.LocalPalette
import kotlinx.coroutines.delay

/**
 * 登录 / 注册 / 忘记密码。
 *
 * - 登录支持「用户名 / 邮箱」+ 密码（不提供邮箱验证码直接登录）；
 * - 注册两种方式：邀请码 + 图形验证码（原流程，默认）或邮箱 + 邮箱验证码（不需要邀请码与图形验证码）；
 * - 忘记密码两步：直接输邮箱发链接；输用户名先看打码邮箱，再补全完整邮箱。
 */
@Composable
fun LoginScreen(
    state: ChatUiState,
    onLogin: (String, String) -> Unit,
    onRegister: (String, String, String, String) -> Unit,
    onSendRegisterEmailCode: (String) -> Unit,
    onRegisterEmail: (String, String, String, String) -> Unit,
    onSubmitForgot: (String) -> Unit,
    onCompleteForgot: (String) -> Unit,
    onBackForgotStep: () -> Unit,
    onSwitchMode: (AuthMode) -> Unit,
    onRefreshCaptcha: () -> Unit,
    onSetServer: (String) -> Unit,
) {
    val palette = LocalPalette.current
    var name by rememberSaveable { mutableStateOf("") }
    var password by rememberSaveable { mutableStateOf("") }
    var invite by rememberSaveable { mutableStateOf("") }
    var answer by rememberSaveable { mutableStateOf("") }
    // 注册子方式：0 = 邀请码注册（默认），1 = 邮箱注册
    var registerEmail by rememberSaveable { mutableStateOf(false) }
    var email by rememberSaveable { mutableStateOf("") }
    var emailCode by rememberSaveable { mutableStateOf("") }
    var forgotInput by rememberSaveable { mutableStateOf("") }
    var fullEmail by rememberSaveable { mutableStateOf("") }
    // 服务器地址：没配过就默认展开，配好了收起只留一行
    var editingServer by remember(state.needsServer) { mutableStateOf(state.needsServer) }
    var serverInput by remember(state.needsServer) { mutableStateOf(state.serverUrl) }

    // 429 倒计时：按服务端给的 retry_after 每秒刷新
    var nowMs by remember { mutableStateOf(System.currentTimeMillis()) }
    LaunchedEffect(state.authCooldownUntil) {
        while (true) {
            nowMs = System.currentTimeMillis()
            if (state.authCooldownUntil <= nowMs) break
            delay(250)
        }
    }
    val cooldownLeft = if (state.authCooldownUntil > nowMs) {
        ((state.authCooldownUntil - nowMs) / 1000L).toInt() + 1
    } else {
        0
    }

    val register = state.authMode == AuthMode.REGISTER
    val forgot = state.authMode == AuthMode.FORGOT
    val loading = state.loggingIn
    val busy = state.authBusy
    // 服务器还是占位地址时，登录按钮没意义——先把地址填上（不开源包才有这个输入框）
    val blocked = BuildConfig.ALLOW_SERVER_SWITCH && state.needsServer && editingServer

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Brush.linearGradient(listOf(palette.pinkPale, palette.pinkMist)))
            .statusBarsPadding(),
        contentAlignment = Alignment.Center,
    ) {
        Surface(
            color = Color.White,
            shape = RoundedCornerShape(20.dp),
            shadowElevation = 18.dp,
            modifier = Modifier
                .padding(horizontal = 20.dp, vertical = 14.dp)
                .widthIn(max = 400.dp),
        ) {
            Column(
                horizontalAlignment = Alignment.CenterHorizontally,
                modifier = Modifier
                    .verticalScroll(rememberScrollState())
                    .padding(horizontal = 22.dp, vertical = 24.dp),
            ) {
                DeckAvatar(
                    url = state.persona.avatarUrl(state.serverUrl, state.avatarVersion),
                    modifier = Modifier
                        .size(72.dp)
                        .shadow(8.dp, CircleShape)
                        .clip(CircleShape),
                )
                Spacer(Modifier.height(10.dp))
                Text(
                    text = state.persona.name.ifBlank { "Agent Deck" },
                    fontSize = 22.sp,
                    fontWeight = FontWeight.Bold,
                    color = palette.ink,
                )
                Spacer(Modifier.height(4.dp))
                Text(
                    text = when {
                        forgot -> "忘记密码 · 用绑定邮箱找回"
                        register && registerEmail -> "用邮箱注册，不需要邀请码"
                        register -> "需要一个邀请码才能注册"
                        else -> "先登录才能跟${state.persona.name.ifBlank { "助手" }}聊天"
                    },
                    fontSize = 12.5.sp,
                    color = palette.inkSoft,
                    textAlign = TextAlign.Center,
                )

                // 上线的私有包把地址写死在包里，不给用户改；只有开源包（自己部署）才显示这一块
                if (BuildConfig.ALLOW_SERVER_SWITCH) {
                    Spacer(Modifier.height(14.dp))
                    ServerBlock(
                        value = serverInput,
                        current = state.serverUrl,
                        editing = editingServer,
                        required = state.needsServer,
                        enabled = !loading,
                        palette = palette,
                        onValueChange = { serverInput = it.take(200) },
                        onToggle = { editingServer = !editingServer },
                        onConnect = {
                            if (serverInput.isNotBlank()) {
                                editingServer = false
                                onSetServer(serverInput.trim())
                            }
                        },
                    )
                }

                Spacer(Modifier.height(18.dp))
                if (forgot) {
                    ForgotHeader(onBack = { onSwitchMode(AuthMode.LOGIN) }, palette = palette)
                } else {
                    AuthTabs(state.authMode, palette, onSwitchMode)
                }

                Spacer(Modifier.height(16.dp))

                when {
                    forgot -> {
                        ForgotForm(
                            state = state,
                            palette = palette,
                            input = forgotInput,
                            onInput = { forgotInput = it.take(254) },
                            fullEmail = fullEmail,
                            onFullEmail = { fullEmail = it.take(254) },
                            cooldownLeft = cooldownLeft,
                            onSubmit = { onSubmitForgot(forgotInput) },
                            onComplete = { onCompleteForgot(fullEmail) },
                            onBackStep = {
                                fullEmail = ""
                                onBackForgotStep()
                            },
                            onSwitchLogin = { onSwitchMode(AuthMode.LOGIN) },
                        )
                    }

                    else -> {
                        AuthField(
                            value = name,
                            onValueChange = { name = it.take(254) },
                            label = when {
                                register && registerEmail -> "用户名（3~20 个字符）"
                                register -> "用户名（3~20 个字符）"
                                else -> "用户名 / 邮箱"
                            },
                            enabled = !loading,
                            palette = palette,
                            keyboardOptions = KeyboardOptions(
                                keyboardType = if (!register) KeyboardType.Email else KeyboardType.Text,
                                imeAction = ImeAction.Next,
                            ),
                        )
                        Spacer(Modifier.height(10.dp))
                        AuthField(
                            value = password,
                            onValueChange = { password = it.take(128) },
                            label = if (register) "密码（至少 8 位）" else "密码",
                            enabled = !loading,
                            palette = palette,
                            isPassword = true,
                            keyboardOptions = KeyboardOptions(
                                keyboardType = KeyboardType.Password,
                                imeAction = when {
                                    register && registerEmail -> ImeAction.Next
                                    register -> ImeAction.Next
                                    else -> ImeAction.Done
                                },
                            ),
                            keyboardActions = KeyboardActions(
                                onDone = { if (!register && !loading) onLogin(name, password) },
                            ),
                        )

                        if (register) {
                            Spacer(Modifier.height(12.dp))
                            SubTabs(
                                left = "用邀请码注册",
                                right = "用邮箱注册",
                                rightSelected = registerEmail,
                                palette = palette,
                                onSwitch = { registerEmail = it },
                            )
                            if (!registerEmail) {
                                Spacer(Modifier.height(10.dp))
                                AuthField(
                                    value = invite,
                                    onValueChange = { invite = it.take(16) },
                                    label = "邀请码",
                                    enabled = !loading,
                                    palette = palette,
                                    keyboardOptions = KeyboardOptions(imeAction = ImeAction.Next),
                                )
                                Spacer(Modifier.height(10.dp))
                                CaptchaRow(
                                    state = state,
                                    palette = palette,
                                    answer = answer,
                                    onAnswer = { answer = it.take(6) },
                                    onRefresh = { if (!state.captchaLoading) onRefreshCaptcha() },
                                    onDone = {
                                        if (!loading) onRegister(name, password, invite, answer)
                                    },
                                )
                            } else {
                                Spacer(Modifier.height(10.dp))
                                AuthField(
                                    value = email,
                                    onValueChange = { email = it.take(254) },
                                    label = "邮箱",
                                    enabled = !loading,
                                    palette = palette,
                                    keyboardOptions = KeyboardOptions(
                                        keyboardType = KeyboardType.Email,
                                        imeAction = ImeAction.Next,
                                    ),
                                )
                                Spacer(Modifier.height(10.dp))
                                Row(verticalAlignment = Alignment.CenterVertically) {
                                    OutlinedTextField(
                                        value = emailCode,
                                        onValueChange = { emailCode = it.filter(Char::isDigit).take(6) },
                                        label = { Text("邮箱验证码（6 位）", fontSize = 13.sp) },
                                        singleLine = true,
                                        enabled = !loading,
                                        keyboardOptions = KeyboardOptions(
                                            keyboardType = KeyboardType.NumberPassword,
                                            imeAction = ImeAction.Done,
                                        ),
                                        keyboardActions = KeyboardActions(
                                            onDone = {
                                                if (!loading && !busy) {
                                                    onRegisterEmail(name, password, email, emailCode)
                                                }
                                            },
                                        ),
                                        shape = RoundedCornerShape(12.dp),
                                        colors = fieldColors(palette),
                                        modifier = Modifier.weight(1f),
                                    )
                                    Spacer(Modifier.width(10.dp))
                                    Surface(
                                        onClick = {
                                            if (cooldownLeft == 0 && !busy && !loading) {
                                                onSendRegisterEmailCode(email)
                                            }
                                        },
                                        enabled = cooldownLeft == 0 && !busy && !loading,
                                        shape = RoundedCornerShape(12.dp),
                                        color = palette.softFill,
                                        border = androidx.compose.foundation.BorderStroke(1.dp, palette.line),
                                        modifier = Modifier
                                            .width(112.dp)
                                            .height(56.dp),
                                    ) {
                                        Box(contentAlignment = Alignment.Center) {
                                            Text(
                                                text = when {
                                                    busy -> "发送中…"
                                                    cooldownLeft > 0 -> "${cooldownLeft}s 后重发"
                                                    else -> "发送验证码"
                                                },
                                                fontSize = 11.5.sp,
                                                color = if (cooldownLeft > 0 || busy) {
                                                    palette.inkSoft
                                                } else {
                                                    palette.accent
                                                },
                                            )
                                        }
                                    }
                                }
                                Spacer(Modifier.height(4.dp))
                                FormHint(
                                    text = "6 位数字验证码，10 分钟内有效；重新发送后旧码作废。邮箱已注册会提示直接登录。",
                                    palette = palette,
                                )
                            }
                        } else {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.End,
                            ) {
                                TextButton(
                                    onClick = { onSwitchMode(AuthMode.FORGOT) },
                                    enabled = !loading,
                                    contentPadding = androidx.compose.foundation.layout.PaddingValues(
                                        horizontal = 4.dp,
                                        vertical = 0.dp,
                                    ),
                                ) {
                                    Text("忘记密码？", fontSize = 12.sp, color = palette.accent)
                                }
                            }
                        }

                        AuthMessages(state, palette)

                        Spacer(Modifier.height(12.dp))
                        GradientButton(
                            text = when {
                                loading -> "处理中…"
                                blocked -> "连接服务器"
                                register -> "注册并登录"
                                else -> "登录"
                            },
                            enabled = !loading && !(forgot && busy),
                            palette = palette,
                            loading = loading,
                            onClick = {
                                if (blocked) {
                                    if (serverInput.isNotBlank()) {
                                        editingServer = false
                                        onSetServer(serverInput.trim())
                                    }
                                } else if (register) {
                                    if (registerEmail) {
                                        onRegisterEmail(name, password, email, emailCode)
                                    } else {
                                        onRegister(name, password, invite, answer)
                                    }
                                } else {
                                    onLogin(name, password)
                                }
                            },
                        )

                        Spacer(Modifier.height(12.dp))
                        Text(
                            text = when {
                                register && registerEmail -> "邮箱注册成功会自动登录；老用户可返回登录后在用户中心绑定邮箱"
                                register -> "邀请码可以找已注册的朋友要"
                                else -> "邀请制 · 也可直接输入已绑定的邮箱登录"
                            },
                            fontSize = 10.5.sp,
                            color = palette.inkSoft.copy(alpha = 0.8f),
                            textAlign = TextAlign.Center,
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun AuthMessages(state: ChatUiState, palette: DeckPalette) {
    state.loginError?.let {
        Spacer(Modifier.height(10.dp))
        Text(
            text = it,
            color = androidx.compose.material3.MaterialTheme.colorScheme.error,
            fontSize = 12.5.sp,
            textAlign = TextAlign.Center,
            modifier = Modifier.fillMaxWidth(),
        )
    }
    state.authNotice?.let {
        Spacer(Modifier.height(10.dp))
        Surface(
            color = palette.softFill,
            shape = RoundedCornerShape(10.dp),
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text(
                text = it,
                color = palette.ink,
                fontSize = 12.5.sp,
                lineHeight = 18.sp,
                textAlign = TextAlign.Center,
                modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp),
            )
        }
    }
}

@Composable
private fun FormHint(text: String, palette: DeckPalette) {
    Text(
        text = text,
        fontSize = 10.5.sp,
        color = palette.inkSoft,
        lineHeight = 15.sp,
        modifier = Modifier.fillMaxWidth(),
    )
}

@Composable
private fun ForgotHeader(onBack: () -> Unit, palette: DeckPalette) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth(),
    ) {
        TextButton(onClick = onBack, contentPadding = androidx.compose.foundation.layout.PaddingValues(0.dp)) {
            Text("‹ 返回登录", fontSize = 13.sp, color = palette.accent)
        }
    }
}

@Composable
private fun ForgotForm(
    state: ChatUiState,
    palette: DeckPalette,
    input: String,
    onInput: (String) -> Unit,
    fullEmail: String,
    onFullEmail: (String) -> Unit,
    cooldownLeft: Int,
    onSubmit: () -> Unit,
    onComplete: () -> Unit,
    onBackStep: () -> Unit,
    onSwitchLogin: () -> Unit,
) {
    val busy = state.authBusy
    val loading = state.loggingIn
    if (state.forgotStep == 2) {
        Text(
            text = "请确认这是你的邮箱（已打码），然后输入完整邮箱地址：",
            fontSize = 12.sp,
            color = palette.ink,
            lineHeight = 18.sp,
            modifier = Modifier.fillMaxWidth(),
        )
        Spacer(Modifier.height(8.dp))
        state.forgotMasked.forEach { masked ->
            Surface(
                color = palette.softFill,
                shape = RoundedCornerShape(8.dp),
                modifier = Modifier.fillMaxWidth().padding(bottom = 6.dp),
            ) {
                Text(
                    text = masked,
                    fontSize = 14.sp,
                    fontWeight = FontWeight.Medium,
                    color = palette.ink,
                    modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp),
                )
            }
        }
        Spacer(Modifier.height(4.dp))
        Text(
            text = "用户名：${state.forgotIdentifier}。填错邮箱不会发信，服务端会校验归属。",
            fontSize = 11.sp,
            color = palette.inkSoft,
            modifier = Modifier.fillMaxWidth(),
        )
        Spacer(Modifier.height(10.dp))
        AuthField(
            value = fullEmail,
            onValueChange = onFullEmail,
            label = "完整邮箱地址",
            enabled = !busy,
            palette = palette,
            keyboardOptions = KeyboardOptions(
                keyboardType = KeyboardType.Email,
                imeAction = ImeAction.Done,
            ),
            keyboardActions = KeyboardActions(onDone = { if (!busy && cooldownLeft == 0) onComplete() }),
        )

        AuthMessages(state, palette)
        Spacer(Modifier.height(12.dp))
        GradientButton(
            text = when {
                busy -> "发送中…"
                cooldownLeft > 0 -> "${cooldownLeft}s 后重试"
                else -> "发送重置链接"
            },
            enabled = !busy && cooldownLeft == 0 && !loading,
            palette = palette,
            loading = busy,
            onClick = onComplete,
        )
        Spacer(Modifier.height(6.dp))
        Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            TextButton(onClick = onBackStep, enabled = !busy) {
                Text("换个用户名", fontSize = 12.sp, color = palette.accent)
            }
            TextButton(onClick = onSwitchLogin) {
                Text("返回登录", fontSize = 12.sp, color = palette.inkSoft)
            }
        }
    } else {
        Text(
            text = "输入邮箱可直接发送重置链接；输入用户名会先显示打码邮箱，再补全完整邮箱。链接 15 分钟内有效、只能用一次。",
            fontSize = 12.sp,
            color = palette.inkSoft,
            lineHeight = 18.sp,
            modifier = Modifier.fillMaxWidth(),
        )
        Spacer(Modifier.height(10.dp))
        AuthField(
            value = input,
            onValueChange = onInput,
            label = "用户名 / 邮箱",
            enabled = !busy,
            palette = palette,
            keyboardOptions = KeyboardOptions(
                keyboardType = KeyboardType.Email,
                imeAction = ImeAction.Done,
            ),
            keyboardActions = KeyboardActions(onDone = { if (!busy && cooldownLeft == 0) onSubmit() }),
        )
        AuthMessages(state, palette)
        Spacer(Modifier.height(12.dp))
        GradientButton(
            text = when {
                busy -> "处理中…"
                cooldownLeft > 0 -> "${cooldownLeft}s 后重试"
                input.contains('@') -> "发送重置链接"
                else -> "下一步"
            },
            enabled = !busy && cooldownLeft == 0 && !loading,
            palette = palette,
            loading = busy,
            onClick = onSubmit,
        )
        Spacer(Modifier.height(8.dp))
        TextButton(onClick = onSwitchLogin, enabled = !busy) {
            Text("返回登录", fontSize = 12.5.sp, color = palette.accent)
        }
    }
}

@Composable
private fun CaptchaRow(
    state: ChatUiState,
    palette: DeckPalette,
    answer: String,
    onAnswer: (String) -> Unit,
    onRefresh: () -> Unit,
    onDone: () -> Unit,
) {
    val loading = state.loggingIn
    Row(verticalAlignment = Alignment.CenterVertically) {
        OutlinedTextField(
            value = answer,
            onValueChange = onAnswer,
            label = { Text("验证码", fontSize = 13.sp) },
            singleLine = true,
            enabled = !loading,
            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Done),
            keyboardActions = KeyboardActions(onDone = { onDone() }),
            shape = RoundedCornerShape(12.dp),
            colors = fieldColors(palette),
            modifier = Modifier.weight(1f),
        )
        Spacer(Modifier.width(10.dp))
        Surface(
            onClick = onRefresh,
            shape = RoundedCornerShape(12.dp),
            color = palette.softFill,
            border = androidx.compose.foundation.BorderStroke(1.dp, palette.line),
            modifier = Modifier
                .width(108.dp)
                .height(56.dp),
        ) {
            Box(contentAlignment = Alignment.Center) {
                if (state.captchaLoading || state.captcha == null) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(18.dp),
                        strokeWidth = 2.dp,
                        color = palette.accent,
                    )
                } else {
                    // 后端给的是 data:image/png;base64,...，Coil 不一定解得了 data URI，
                    // 自己解码成 Bitmap 最稳。
                    val bitmap = remember(state.captcha.image) {
                        decodeDataUrl(state.captcha.image)
                    }
                    if (bitmap != null) {
                        Image(
                            bitmap = bitmap.asImageBitmap(),
                            contentDescription = "图形验证码，点一下换一张",
                            contentScale = ContentScale.Fit,
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(56.dp),
                        )
                    } else {
                        Text(
                            "点我刷新",
                            fontSize = 10.5.sp,
                            color = palette.inkSoft,
                        )
                    }
                }
            }
        }
    }
    Spacer(Modifier.height(4.dp))
    Text(
        text = "点验证码图片可以换一张",
        fontSize = 10.5.sp,
        color = palette.inkSoft,
        modifier = Modifier.fillMaxWidth(),
    )
}

/**
 * 服务器地址：没有它 App 连不上任何地方。
 *
 * 仓库里不放真实地址，所以第一次装完必须让用户自己填一次；填过就记住，
 * 换服务器在用户中心里也能改。
 */
@Composable
private fun ServerBlock(
    value: String,
    current: String,
    editing: Boolean,
    required: Boolean,
    enabled: Boolean,
    palette: DeckPalette,
    onValueChange: (String) -> Unit,
    onToggle: () -> Unit,
    onConnect: () -> Unit,
) {
    if (!editing) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier
                .fillMaxWidth()
                .clip(RoundedCornerShape(10.dp))
                .background(palette.softFill)
                .padding(horizontal = 11.dp, vertical = 8.dp),
        ) {
            Text("服务器", fontSize = 11.5.sp, color = palette.inkSoft)
            Spacer(Modifier.width(8.dp))
            Text(
                text = current.ifBlank { "未配置" },
                fontSize = 11.5.sp,
                color = palette.ink,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                modifier = Modifier.weight(1f),
            )
            Text(
                text = "切换",
                fontSize = 11.5.sp,
                color = palette.accent,
                modifier = Modifier
                    .clip(RoundedCornerShape(6.dp))
                    .clickable(onClick = onToggle)
                    .padding(horizontal = 5.dp, vertical = 2.dp),
            )
        }
        return
    }

    Column(modifier = Modifier.fillMaxWidth()) {
        if (required) {
            Text(
                text = "先填服务器地址（部署 Agent Deck 的那个域名）",
                fontSize = 11.5.sp,
                color = palette.pinkDeep,
                modifier = Modifier.padding(bottom = 6.dp),
            )
        }
        OutlinedTextField(
            value = value,
            onValueChange = onValueChange,
            label = { Text("服务器地址", fontSize = 13.sp) },
            placeholder = { Text("https://你的域名", fontSize = 12.sp) },
            singleLine = true,
            enabled = enabled,
            keyboardOptions = KeyboardOptions(
                keyboardType = KeyboardType.Uri,
                imeAction = ImeAction.Done,
            ),
            keyboardActions = KeyboardActions(onDone = { onConnect() }),
            shape = RoundedCornerShape(12.dp),
            colors = fieldColors(palette),
            modifier = Modifier.fillMaxWidth(),
        )
        Spacer(Modifier.height(6.dp))
        Row(verticalAlignment = Alignment.CenterVertically) {
            TextButton(onClick = onConnect, enabled = enabled) {
                Text("连接", color = palette.accent, fontSize = 12.5.sp)
            }
            if (!required) {
                TextButton(onClick = onToggle) {
                    Text("取消", color = palette.inkSoft, fontSize = 12.5.sp)
                }
            }
        }
    }
}

@Composable
private fun AuthTabs(
    mode: AuthMode,
    palette: DeckPalette,
    onSwitch: (AuthMode) -> Unit,
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(10.dp))
            .background(palette.pinkMist.copy(alpha = 0.7f))
            .padding(3.dp),
    ) {
        TabItem(
            text = "登录",
            selected = mode == AuthMode.LOGIN,
            palette = palette,
            modifier = Modifier.weight(1f),
        ) { onSwitch(AuthMode.LOGIN) }
        TabItem(
            text = "注册",
            selected = mode == AuthMode.REGISTER,
            palette = palette,
            modifier = Modifier.weight(1f),
        ) { onSwitch(AuthMode.REGISTER) }
    }
}

@Composable
private fun SubTabs(
    left: String,
    right: String,
    rightSelected: Boolean,
    palette: DeckPalette,
    onSwitch: (Boolean) -> Unit,
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(9.dp))
            .background(palette.softFill)
            .padding(2.dp),
    ) {
        SubTabItem(left, !rightSelected, palette, Modifier.weight(1f)) { onSwitch(false) }
        SubTabItem(right, rightSelected, palette, Modifier.weight(1f)) { onSwitch(true) }
    }
}

@Composable
private fun SubTabItem(
    text: String,
    selected: Boolean,
    palette: DeckPalette,
    modifier: Modifier = Modifier,
    onClick: () -> Unit,
) {
    Box(
        contentAlignment = Alignment.Center,
        modifier = modifier
            .clip(RoundedCornerShape(7.dp))
            .background(if (selected) Color.White else Color.Transparent)
            .clickable(onClick = onClick)
            .padding(vertical = 7.dp),
    ) {
        Text(
            text = text,
            fontSize = 12.5.sp,
            fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Normal,
            color = if (selected) palette.accent else palette.inkSoft,
        )
    }
}

@Composable
private fun TabItem(
    text: String,
    selected: Boolean,
    palette: DeckPalette,
    modifier: Modifier = Modifier,
    onClick: () -> Unit,
) {
    Box(
        contentAlignment = Alignment.Center,
        modifier = modifier
            .clip(RoundedCornerShape(8.dp))
            .background(if (selected) Color.White else Color.Transparent)
            .clickable(onClick = onClick)
            .padding(vertical = 8.dp),
    ) {
        Text(
            text = text,
            fontSize = 13.sp,
            fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Normal,
            color = if (selected) palette.accent else palette.inkSoft,
        )
    }
}

@Composable
private fun GradientButton(
    text: String,
    enabled: Boolean,
    loading: Boolean,
    palette: DeckPalette,
    onClick: () -> Unit,
) {
    val shape = RoundedCornerShape(12.dp)
    Surface(
        onClick = { if (enabled) onClick() },
        enabled = enabled,
        shape = shape,
        color = Color.Transparent,
        modifier = Modifier
            .fillMaxWidth()
            .height(46.dp)
            .shadow(if (enabled) 6.dp else 0.dp, shape)
            .background(
                if (enabled) Brush.linearGradient(listOf(palette.accent, palette.pinkDeep))
                else Brush.linearGradient(listOf(palette.line, palette.line)),
                shape,
            ),
    ) {
        Box(contentAlignment = Alignment.Center) {
            if (loading) {
                CircularProgressIndicator(
                    modifier = Modifier.size(18.dp),
                    strokeWidth = 2.dp,
                    color = Color.White,
                )
            } else {
                Text(
                    text = text,
                    fontSize = 15.sp,
                    fontWeight = FontWeight.SemiBold,
                    color = if (enabled) Color.White else palette.inkSoft,
                )
            }
        }
    }
}

@Composable
private fun fieldColors(palette: DeckPalette) = OutlinedTextFieldDefaults.colors(
    focusedBorderColor = palette.accent,
    unfocusedBorderColor = palette.line,
    focusedLabelColor = palette.accent,
    unfocusedLabelColor = palette.inkSoft,
    cursorColor = palette.accent,
    focusedContainerColor = Color.White,
    unfocusedContainerColor = Color.White,
)

@Composable
private fun AuthField(
    value: String,
    onValueChange: (String) -> Unit,
    label: String,
    enabled: Boolean,
    palette: DeckPalette,
    isPassword: Boolean = false,
    keyboardOptions: KeyboardOptions = KeyboardOptions.Default,
    keyboardActions: KeyboardActions = KeyboardActions.Default,
) {
    OutlinedTextField(
        value = value,
        onValueChange = onValueChange,
        label = { Text(label, fontSize = 13.sp) },
        singleLine = true,
        enabled = enabled,
        visualTransformation = if (isPassword) PasswordVisualTransformation()
        else VisualTransformation.None,
        keyboardOptions = keyboardOptions,
        keyboardActions = keyboardActions,
        shape = RoundedCornerShape(12.dp),
        colors = fieldColors(palette),
        modifier = Modifier.fillMaxWidth(),
    )
}

/** 首屏探活时的占位。 */
@Composable
fun SplashScreen() {
    val palette = LocalPalette.current
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Brush.linearGradient(listOf(palette.pinkPale, palette.pinkMist))),
        contentAlignment = Alignment.Center,
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center,
        ) {
            CircularProgressIndicator(strokeWidth = 3.dp, color = palette.accent)
            Spacer(Modifier.height(14.dp))
            Text("连服务器…", fontSize = 13.sp, color = palette.inkSoft)
        }
    }
}

/** 把 data:image/png;base64,... 解成 Bitmap。 */
private fun decodeDataUrl(data: String?): android.graphics.Bitmap? = runCatching {
    if (data.isNullOrBlank()) return null
    val payload = if (data.contains("base64,")) data.substringAfter("base64,") else data
    val bytes = android.util.Base64.decode(payload, android.util.Base64.DEFAULT)
    android.graphics.BitmapFactory.decodeByteArray(bytes, 0, bytes.size)
}.getOrNull()
