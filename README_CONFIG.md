# 本地配置文件说明

## 概述

为了保护敏感信息（如API密钥），系统支持使用本地配置文件 `config.local.py`。这个文件不会被提交到git仓库。

## 使用方法

1. **复制示例文件**：
   ```bash
   cp config.local.py.example config.local.py
   ```

2. **编辑配置文件**：
   打开 `config.local.py`，填入你的API密钥和其他配置：
   ```python
   # AI配置
   AI_CONFIG = {
       "provider": "kimi",  # Kimi Code 订阅；也支持 aigw、gemini、openrouter
       "api_key": "YOUR_API_KEY_HERE",  # 在这里填入你的API密钥
       "base_url": "https://api.kimi.com/coding",
       "model": "k3.2-flash",
   }
   ```

3. **配置优先级**：
   - 第一优先级：`config.local.py` 中的配置
   - 第二优先级：环境变量（如 `AI_API_KEY`）
   - 第三优先级：`config.py` 中的默认值

## 支持的配置项

### AI配置 (AI_CONFIG)
- `provider`: AI服务提供商（默认 `kimi`，也支持 `aigw`、`gemini`、`openrouter`）
- `api_key`: API密钥；GitHub Actions 文本 AI 使用 `KIMI_API_KEY`
- `base_url`: Kimi Code 订阅为 `https://api.kimi.com/coding`
- `model`: Kimi Code 订阅模型 ID（当前 `k3.2-flash`）
- GitHub Actions 固定 `AI_REASONING_EFFORT=low`，请求使用顶层 `reasoning_effort`

### 邮件配置 (EMAIL_CONFIG)
- `sender_email`: 发件人邮箱（GitHub Secret `EMAIL_SENDER`）
- `sender_password`: 发件人密码/授权码（GitHub Secret `EMAIL_PASSWORD`）
- `recipients`: 可选收件人列表；也可用 `EMAIL_RECIPIENTS` 以逗号或分号覆盖默认值
- 默认日报/周报收件人为 `594836947@qq.com`、`huyinze4664@gmail.com`、
  `pigmike6@gmail.com`、`23300190005@m.fudan.edu.cn`

### 微信推送配置 (WECHAT_CONFIG)
- `enabled`: 是否启用微信推送（True/False）
- `sendkey`: Server酱SendKey

## 安全提示

- ✅ `config.local.py` 已在 `.gitignore` 中，不会被提交到git
- ✅ 不要将 `config.local.py` 文件分享给他人
- ✅ 如果使用git，确保 `config.local.py` 没有被意外提交

## 示例

完整的 `config.local.py` 示例：

```python
"""
本地配置文件
此文件不会被提交到git
"""

# AI配置
AI_CONFIG = {
    "provider": "kimi",
    "api_key": "sk-REPLACE_ME",
    "base_url": "https://api.kimi.com/coding",
    "model": "k3.2-flash",
}

# 邮件配置（可选）
EMAIL_CONFIG = {
    "sender_email": "your_email@example.com",
    "sender_password": "your_app_password",
}

# 微信推送配置（可选）
WECHAT_CONFIG = {
    "enabled": True,
    "sendkey": "SCT1234567890abcdef",
}
```
