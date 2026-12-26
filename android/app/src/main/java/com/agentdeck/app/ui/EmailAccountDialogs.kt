package com.agentdeck.app.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.AlertDialog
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
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.agentdeck.app.DeckApp
import com.agentdeck.app.data.Account
import com.agentdeck.app.data.DeckException
import com.agentdeck.app.ui.theme.DeckPalette
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

private val DIALOG_ERROR = Color(0xFFD9534F)

private fun looksLikeEmail(raw: String): Boolean {
    val addr = raw.trim()
    val at = addr.indexOf('@')
    return addr.length in 3..254 && at > 0 && at < addr.length - 1 &&
        !addr.any { it.isWhitespace() } && addr.substring(at + 1).contains('.')
}

private fun errorText(e: Exception, fallback: String): String = when (e) {
    is DeckException -> e.message.orEmpty().ifBlank { "$fallback（${e.code}）" }
    else -> "$fallback：${e.message ?: "网络异常"}"
}

/**
 * 绑定新邮箱表单：邮箱 + 6 位验证码（60 秒冷却）。
 *
 * 限制（409 / 400 / 429 / 503）的 detail 直接展示；401 由 DeckApi 全局回登录页。
 */
@Composable
fun BindEmailDialog(
    palette: DeckPalette,
    onDismiss: () -> Unit,
    onBound: (Account) -> Unit,
) {
    val scope = rememberCoroutineScope()
    var email by remember { mutableStateOf("") }
    var code by remember { mutableStateOf("") }
    var sending by remember { mutableStateOf(false) }
    var binding by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var notice by remember { mutableStateOf<String?>(null) }
    var cooldownUntil by remember { mutableStateOf(0L) }
    var nowMs by remember { mutableStateOf(System.currentTimeMillis()) }

    LaunchedEffect(cooldownUntil) {
        while (true) {
            nowMs = System.currentTimeMillis()
            if (cooldownUntil <= nowMs) break
            delay(250)
        }
    }
    val cooldownLeft = if (cooldownUntil > nowMs) ((cooldownUntil - nowMs) / 1000L).toInt() + 1 else 0
    val busy = sending || binding

    AlertDialog(
        onDismissRequest = { if (!busy) onDismiss() },
        containerColor = Color.White,
        title = { Text("绑定新邮箱", fontSize = 17.sp, color = palette.ink) },
        text = {
            Column {
                Text(
                    "绑定后可以用这个邮箱登录，也可以用它找回密码。一个邮箱只能绑定一个账号。",
                    fontSize = 12.sp,
                    color = palette.inkSoft,
                    lineHeight = 18.sp,
                )
                Spacer(Modifier.height(10.dp))
                OutlinedTextField(
                    value = email,
                    onValueChange = { email = it.take(254); error = null },
                    label = { Text("邮箱地址", fontSize = 12.5.sp) },
                    singleLine = true,
                    enabled = !busy,
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Email),
                    colors = dialogFieldColors(palette),
                    modifier = Modifier.fillMaxWidth(),
                )
                Spacer(Modifier.height(8.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    OutlinedTextField(
                        value = code,
                        onValueChange = { code = it.filter(Char::isDigit).take(6); error = null },
                        label = { Text("邮箱验证码", fontSize = 12.5.sp) },
                        singleLine = true,
                        enabled = !busy,
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
                        colors = dialogFieldColors(palette),
                        modifier = Modifier.weight(1f),
                    )
                    Spacer(Modifier.width(8.dp))
                    TextButton(
                        enabled = !busy && cooldownLeft == 0,
                        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 4.dp),
                        onClick = {
                            val addr = email.trim()
                            if (!looksLikeEmail(addr)) {
                                error = "请填写正确的邮箱地址"
                                return@TextButton
                            }
                            error = null
                            notice = null
                            sending = true
                            scope.launch {
                                try {
                                    val sent = DeckApp.instance.api.sendBindEmailCode(addr)
                                    notice = "验证码已发送到 $addr，10 分钟内有效"
                                    cooldownUntil = System.currentTimeMillis() + sent.retryAfter.coerceAtLeast(1) * 1000L
                                } catch (e: DeckException) {
                                    error = errorText(e, "发送失败")
                                    val sec = e.retryAfter ?: 0
                                    if (e.code == 429 && sec > 0) {
                                        cooldownUntil = System.currentTimeMillis() + sec * 1000L
                                    }
                                } catch (e: Exception) {
                                    error = errorText(e, "发送失败")
                                } finally {
                                    sending = false
                                }
                            }
                        },
                    ) {
                        Text(
                            text = when {
                                sending -> "发送中…"
                                cooldownLeft > 0 -> "${cooldownLeft}s"
                                else -> "发送验证码"
                            },
                            fontSize = 12.sp,
                            color = if (busy || cooldownLeft > 0) palette.inkSoft else palette.accent,
                        )
                    }
                }
                notice?.let {
                    Spacer(Modifier.height(6.dp))
                    Text(it, fontSize = 11.5.sp, color = palette.accent, lineHeight = 16.sp)
                }
                error?.let {
                    Spacer(Modifier.height(6.dp))
                    Text(it, fontSize = 11.5.sp, color = DIALOG_ERROR, lineHeight = 16.sp)
                }
            }
        },
        confirmButton = {
            TextButton(
                enabled = !busy && email.isNotBlank() && code.isNotBlank(),
                onClick = {
                    val addr = email.trim()
                    if (!looksLikeEmail(addr)) {
                        error = "请填写正确的邮箱地址"
                        return@TextButton
                    }
                    error = null
                    notice = null
                    binding = true
                    scope.launch {
                        try {
                            val account = DeckApp.instance.api.bindEmail(addr, code.trim())
                            binding = false
                            onBound(account)
                            onDismiss()
                        } catch (e: DeckException) {
                            binding = false
                            error = errorText(e, "绑定失败")
                        } catch (e: Exception) {
                            binding = false
                            error = errorText(e, "绑定失败")
                        }
                    }
                },
            ) {
                Text(
                    text = if (binding) "绑定中…" else "确认绑定",
                    color = if (!busy && email.isNotBlank() && code.isNotBlank()) palette.accent else palette.inkSoft,
                )
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss, enabled = !busy) {
                Text("取消", color = palette.inkSoft)
            }
        },
    )
}

/**
 * 已登录状态下「用邮箱改密码」：从已绑定邮箱里选一个，发送 15 分钟一次性重置链接。
 * 链接要在邮件里打开；改密成功后所有旧登录态失效，需要重新登录。
 */
@Composable
fun ResetByEmailDialog(
    palette: DeckPalette,
    emails: List<String>,
    onDismiss: () -> Unit,
) {
    val scope = rememberCoroutineScope()
    var selected by remember(emails) { mutableStateOf(emails.firstOrNull().orEmpty()) }
    var sending by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var notice by remember { mutableStateOf<String?>(null) }
    var cooldownUntil by remember { mutableStateOf(0L) }
    var nowMs by remember { mutableStateOf(System.currentTimeMillis()) }

    LaunchedEffect(cooldownUntil) {
        while (true) {
            nowMs = System.currentTimeMillis()
            if (cooldownUntil <= nowMs) break
            delay(250)
        }
    }
    val cooldownLeft = if (cooldownUntil > nowMs) ((cooldownUntil - nowMs) / 1000L).toInt() + 1 else 0
    val canSend = !sending && cooldownLeft == 0 && selected.isNotBlank()

    AlertDialog(
        onDismissRequest = { if (!sending) onDismiss() },
        containerColor = Color.White,
        title = { Text("用邮箱改密码", fontSize = 17.sp, color = palette.ink) },
        text = {
            Column {
                if (emails.isEmpty()) {
                    Text(
                        "这个账号还没有绑定邮箱，请先绑定邮箱后再用邮箱改密码。",
                        fontSize = 12.5.sp,
                        color = palette.inkSoft,
                        lineHeight = 18.sp,
                    )
                } else {
                    Text(
                        "选择要接收重置链接的邮箱：",
                        fontSize = 12.5.sp,
                        color = palette.inkSoft,
                    )
                    Spacer(Modifier.height(8.dp))
                    emails.forEach { addr ->
                        val isSelected = addr == selected
                        Surface(
                            shape = RoundedCornerShape(10.dp),
                            color = if (isSelected) palette.softFill else Color.White,
                            border = BorderStroke(1.dp, if (isSelected) palette.accent else palette.line),
                            modifier = Modifier
                                .fillMaxWidth()
                                .padding(bottom = 6.dp)
                                .clickable(enabled = !sending) { selected = addr },
                        ) {
                            Row(
                                verticalAlignment = Alignment.CenterVertically,
                                modifier = Modifier.padding(horizontal = 10.dp, vertical = 9.dp),
                            ) {
                                Text(
                                    text = addr,
                                    fontSize = 12.5.sp,
                                    fontWeight = if (isSelected) FontWeight.Medium else FontWeight.Normal,
                                    color = palette.ink,
                                    modifier = Modifier.weight(1f),
                                )
                                if (isSelected) {
                                    Text("已选择", fontSize = 10.5.sp, color = palette.accent)
                                }
                            }
                        }
                    }
                    Text(
                        "链接 15 分钟内有效、只能使用一次；修改成功后所有旧登录态都会失效，需要重新登录。",
                        fontSize = 11.sp,
                        color = palette.inkSoft,
                        lineHeight = 16.sp,
                    )
                }
                notice?.let {
                    Spacer(Modifier.height(8.dp))
                    Text(it, fontSize = 12.sp, color = palette.accent, lineHeight = 17.sp)
                }
                error?.let {
                    Spacer(Modifier.height(8.dp))
                    Text(it, fontSize = 12.sp, color = DIALOG_ERROR, lineHeight = 17.sp)
                }
            }
        },
        confirmButton = {
            TextButton(
                enabled = canSend,
                onClick = {
                    val target = selected
                    if (target.isBlank()) return@TextButton
                    error = null
                    notice = null
                    sending = true
                    scope.launch {
                        try {
                            val sent = DeckApp.instance.api.requestPasswordReset(target, null)
                            notice = "重置链接已发送到 $target，请查收邮件（15 分钟内有效）"
                            cooldownUntil = System.currentTimeMillis() + sent.retryAfter.coerceAtLeast(1) * 1000L
                        } catch (e: DeckException) {
                            error = errorText(e, "发送失败")
                            val sec = e.retryAfter ?: 0
                            if (e.code == 429 && sec > 0) {
                                cooldownUntil = System.currentTimeMillis() + sec * 1000L
                            }
                        } catch (e: Exception) {
                            error = errorText(e, "发送失败")
                        } finally {
                            sending = false
                        }
                    }
                },
            ) {
                Text(
                    text = when {
                        sending -> "发送中…"
                        cooldownLeft > 0 -> "${cooldownLeft}s 后重发"
                        else -> "发送重置链接"
                    },
                    color = if (canSend) palette.accent else palette.inkSoft,
                )
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss, enabled = !sending) {
                Text("关闭", color = palette.inkSoft)
            }
        },
    )
}

@Composable
private fun dialogFieldColors(palette: DeckPalette) = OutlinedTextFieldDefaults.colors(
    focusedBorderColor = palette.accent,
    unfocusedBorderColor = palette.line,
    focusedLabelColor = palette.accent,
    unfocusedLabelColor = palette.inkSoft,
    cursorColor = palette.accent,
    focusedContainerColor = Color.White,
    unfocusedContainerColor = Color.White,
)
