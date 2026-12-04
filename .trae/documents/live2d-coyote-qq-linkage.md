# Live2D 桌面端 × QQ 消息联动 DG-Lab 郊狼（Coyote）脉冲发生器接入文档

本规范详细说明如何让 **手机 / 电脑 QQ 端的对话消息** 实时同步至 Live2D 桌面端，并**直接触发桌面端现有的 DG-Lab 郊狼情趣脉冲发生器控制模块**（达到在 QQ 聊天与在桌面端聊天 100% 同等触发物理电击的效果）。

---

## 一、 整体联动架构与原理

```text
       ┌───────────────┐
       │   用户手机 QQ  │
       └───────┬───────┘
               │ 1. 聊天消息（文字 / 语音 / 互动）
               ▼
       ┌───────────────┐
       │ AstrBot 主服务│
       │ (插件端处理)   │
       └───────┬───────┘
               │ 2. 情绪分析、好感度匹配、惩罚关键词检测
               │    智能生成郊狼脉冲参数（通道/强度/波形/时长）
               ▼
       ┌────────────────────────┐
       │ SuzuBridge 桥接服务     │
       │ (http://127.0.0.1:6199)│
       └───────┬────────────────┘
               │ 3. 毫秒级长连接推送 (SSE /suzu/room/stream)
               │    或轮询增量 (/suzu/room/messages)
               ▼
       ┌────────────────────────┐
       │ Live2D 桌面端客户端    │ (用户电脑运行中)
       └───────┬────────────────┘
               │ 4. 调用 Live2D 现有的郊狼控制方法
               ▼
       ┌────────────────────────┐
       │ DG-Lab 郊狼脉冲发生器  │ ⚡ 真实物理脉冲释放！
       └────────────────────────┘
```

---

## 二、 插件服务端现已提供的基础设施

服务端已在默认端口（`6199`）新增以下接口，即开即用：

### 1. 超低延迟 SSE 事件长连接（推荐首选）
* **接口路由**：`GET /suzu/room/stream`
* **协议类型**：标准 HTTP Server-Sent Events (SSE)，单向长连接，延迟 **< 5 毫秒**；
* **事件载荷格式（JSON）**：
```json
{
  "event": "qq_chat",
  "source": "qq",
  "timestamp": 1795000000.123,
  "userId": "123456789",
  "nickname": "鱼饼",
  "userMessage": "今天我乖不乖？",
  "botReply": "哼，刚才还惹我生气呢，给你一个小小的惩罚~",
  "emotion": "生氣",
  "affinity": 85,
  "bondStage": "【互信依赖 · 亲近挚友】",
  "coyote": {
    "enabled": true,
    "channel": "both",
    "intensity": 65,
    "pattern": "shock",
    "durationMs": 1800,
    "reason": "bot_angry"
  },
  "actions": [
    {
      "type": "coyote",
      "channel": "both",
      "intensity": 65,
      "pattern": "shock",
      "durationMs": 1800
    }
  ]
}
```

### 2. 历史与轮询接口
* **接口路由**：`GET /suzu/room/messages?since={timestamp}`
* 每次 QQ 对话都会同步存入滚动消息历史，每条记录均包含 `coyote` 脉冲建议对象与 `actions` 动作项。

### 3. 手动/外部脉冲触发调试接口
* **接口路由**：`POST /suzu/coyote/trigger`
* **调试请求体**：`{"intensity": 30, "pattern": "pulse", "durationMs": 1500, "channel": "both"}`

---

## 三、 Live2D 客户端极简接入指南（仅需 10 行代码）

因为 Live2D 桌面端**已经具备控制郊狼的能力**，客户端只需在启动时监听来自桥接的 SSE 消息流即可。

### 接入代码示例（以 JavaScript / TypeScript / Electron / Webview 为例）：

```javascript
/**
 * 初始化 QQ 对话与郊狼脉冲实时联动监听
 * 桥接地址默认为 http://127.0.0.1:6199
 */
function initQQCoyoteLinkage(bridgeBaseUrl = "http://127.0.0.1:6199") {
  const eventSource = new EventSource(`${bridgeBaseUrl}/suzu/room/stream`);

  eventSource.onopen = () => {
    console.log("[CoyoteLinkage] 成功建立与插件端的实时 SSE 联动长连接");
  };

  eventSource.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data);

      // 监听到来自 QQ 端的对话事件
      if (data.event === "qq_chat") {
        console.log(`[CoyoteLinkage] 收到 QQ 对话: 用户说「${data.userMessage}」, 模型回复「${data.botReply}」`);

        // 如果存在郊狼脉冲指令
        if (data.coyote && data.coyote.enabled) {
          const { channel, intensity, pattern, durationMs, reason } = data.coyote;
          console.log(`[CoyoteLinkage] ⚡ 触发郊狼脉冲: 强度=${intensity}%, 模式=${pattern}, 时长=${durationMs}ms, 原因=${reason}`);

          // ========================================================
          // 在这里直接调用你 Live2D 端现有的郊狼脉冲控制函数即可！
          // 示例（替换为你本地实际的控制函数名）：
          // yourCoyoteController.outputPulse({ channel, intensity, pattern, durationMs });
          // ========================================================
        }

        // （可选）同时在桌面端播放角色的表情或说话动画
        if (window.playLive2DMotion) {
          window.playLive2DMotion(data.emotion || "happy");
        }
      }
    } catch (err) {
      console.error("[CoyoteLinkage] 解析事件失败:", err);
    }
  };

  eventSource.onerror = (err) => {
    console.warn("[CoyoteLinkage] 连接异常，EventSource 会自动重连...", err);
  };
}

// 客户端启动时调用
initQQCoyoteLinkage();
```

---

## 四、 智能波形与动态电击映射规则

插件端根据对话内容、当前情绪与好感度，内置了自适应调参引擎（`calculate_coyote_payload`）：

| 场景分类 | 触发条件 | 建议波形 (`pattern`) | 脉冲强度 (`intensity`) | 刺激时长 (`durationMs`) |
| :--- | :--- | :---: | :---: | :---: |
| **严厉惩罚** | 用户在 QQ 说“惩罚我”、“电我”、“错了求饶”、“不听话”等 | `shock` (刺痛强波) | 40% ~ 80% (强刺激) | 2000 ms |
| **角色生气** | 模型被惹怒，当前情绪为【生氣 / 愤怒 / 发怒】 | `shock` (刺痛强波) | 35% ~ 75% | 1800 ms |
| **亲昵撒娇** | 用户在 QQ 表达“喜欢你”、“乖”、“抱抱”、“亲亲”、“贴贴” | `tingle` (酥麻微电流) | 10% ~ 25% (温柔微麻) | 1500 ms |
| **喜悦兴奋** | 模型心情为【开心 / 兴奋 / 喜悦】 | `pulse` (节奏节拍) | 20% ~ 35% | 1000 ms |
| **害羞脸红** | 模型情绪为【害羞 / 脸红 / 娇羞】 | `tingle` (酥麻微电流) | 15% ~ 30% | 1600 ms |
| **常规聊天** | 普通日常闲聊 | `breathe` (起伏呼吸波) | 15% ~ 30%（随好感度微调） | 1200 ms |

---

## 五、 常见问题与在场配置建议

1. **如果在电脑前，希望手机 QQ 也能主动找我搭话并触发电击？**
   * 在 AstrBot 管理面板或插件配置的 `proactive_chat_config` 中：
   * 将 `suppress_on_desktop_presence` 设为 **`false`**（默认开启以防打扰）；
   * 关闭后，即使你在电脑前与桌面端共存，手机 QQ 依然会按设定间隔主动找你搭话，且触发的每一条主动消息都会同步驱动郊狼！
2. **如何确保只有我自己的 QQ 对话才会触发？**
   * 服务端会自动读取 `suzu_live2d.json` 中配置的 `memory_qq`（桌面绑定的 QQ 号）；
   * 只有该 QQ 号与机器人的私聊对话（或桌面端处于在场状态时），才会同步触发脉冲，无需担心群聊其他无关群友误触。
