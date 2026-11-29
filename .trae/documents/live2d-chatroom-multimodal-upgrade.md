# Live2D 桌面端「聊天房多模态交互模式」改造实施文档

本规范详细说明如何将原本单一文字回复的 Live2D 桌面端，升级为**与手机 QQ 完全对齐的「聊天房（Chat Room）多模态消息流」交互模式**（支持图文混排、表情包弹出、人设随拍、AI 实时生图渲染及动作联动）。

---

## 一、 背景与升级价值

### 1. 现状痛点
在此前架构中：
* Live2D 桌面端通过 `POST /suzu/chat` 交互，服务端只返回 `reply` 单一纯文本字符串；
* 模型在聊天中输出的表情包 `[meme:tag]`、人设立绘 `[pic:id]` 以及 Venice AI 实时生图 `[draw:prompt]` 被当成“仅 QQ 端可见”，在桌面端被完全剔除并丢弃；
* 桌面端缺乏像 QQ 一样的“消息列表 / 聊天气泡流”，无法呈现连续对话的历史脉络，更无法让用户在桌面上直接看到模型发送的可爱表情包与自拍照。

### 2. 改造后效果（聊天房模式）
* 桌面端拥有类似悬浮聊天房的交互界面：
  * **文字气泡**：逐句或完整呈现角色发言，可联动语音 TTS 与口型对齐；
  * **表情包气泡**：直接展示模型学习到的沙雕/萌系表情包；
  * **人设立绘与随拍**：模型主动分享生活照片时，桌面端直接弹出精致立绘照片卡片；
  * **AI 实时生图**：当聊到画画或特定场景时，服务端实时完成生成，桌面端即刻展示高清渲染图；
  * **动作表情联动**：在文字/图片弹出的同时，Live2D 模型执行对应的视线、表情与动作序列。

---

## 二、 插件服务端已就绪的基础设施（即开即用）

插件服务端（`core/suzu_bridge.py`）已在当前版本完整完成了以下底层支持，桌面端无需修改服务端代码：

### 1. 资产静态 HTTP 服务器（Asset Server）
服务端自动在相同端口（默认 `6199`）提供图片的公用 HTTP 访问能力：
* **表情包**：`GET /suzu/asset/meme/{filename}`
* **人设图**：`GET /suzu/asset/persona/{filename}`
* **AI 实时生图**：`GET /suzu/asset/generated/{filename}`
> 注：服务端返回数据中会自动组装带有完整 IP 和端口的 `fullUrl`（例如 `http://127.0.0.1:6199/suzu/asset/meme/cat.jpg`），跨设备或本机客户端可直接使用。

### 2. 聊天房消息流轮询与历史接口
* **路由**：`GET /suzu/room/messages?since={timestamp}&limit=20`
* **功能**：供桌面端轮询或启动时拉取最近的聊天消息历史（用户消息、机器人文字、机器人图片气泡均按时序混排存储）。

---

## 三、 聊天接口协议规范 (Protocol Specification v2)

桌面端在向 `POST /suzu/chat` 发起请求后，服务端返回的 JSON 数据结构现已升级扩充：

```json
{
  "ok": true,
  "protocolVersion": 2,
  "requestId": "req_1795000000_123",
  "reply": "今天天气超棒，看我给你发的这张表情包~ 还有我刚画的夕阳！",
  "messages": [
    {
      "id": "req_1795000000_123_0",
      "sender": "bot",
      "type": "text",
      "text": "今天天气超棒，看我给你发的这张表情包~ 还有我刚画的夕阳！"
    },
    {
      "id": "req_1795000000_123_1",
      "sender": "bot",
      "type": "image",
      "imageType": "meme",
      "filename": "cat_happy.jpg",
      "url": "/suzu/asset/meme/cat_happy.jpg",
      "fullUrl": "http://127.0.0.1:6199/suzu/asset/meme/cat_happy.jpg",
      "localPath": "F:\\astrbot\\data\\...\\cat_happy.jpg",
      "alt": "表情包"
    },
    {
      "id": "req_1795000000_123_2",
      "sender": "bot",
      "type": "image",
      "imageType": "generated",
      "filename": "venice_sunset_123.jpg",
      "url": "/suzu/asset/generated/venice_sunset_123.jpg",
      "fullUrl": "http://127.0.0.1:6199/suzu/asset/generated/venice_sunset_123.jpg",
      "localPath": "F:\\astrbot\\data\\...\\venice_sunset_123.jpg",
      "alt": "少女站在夕阳下的桥边"
    }
  ],
  "images": [
    {
      "type": "image",
      "imageType": "meme",
      "filename": "cat_happy.jpg",
      "fullUrl": "http://127.0.0.1:6199/suzu/asset/meme/cat_happy.jpg",
      "alt": "表情包"
    },
    {
      "type": "image",
      "imageType": "generated",
      "filename": "venice_sunset_123.jpg",
      "fullUrl": "http://127.0.0.1:6199/suzu/asset/generated/venice_sunset_123.jpg",
      "alt": "少女站在夕阳下的桥边"
    }
  ],
  "emotion": "开心",
  "affinity": 85,
  "bondStage": "【互信依赖 · 亲近挚友】",
  "visionUsed": false,
  "actions": [
    {
      "type": "motion",
      "name": "nod"
    }
  ],
  "sequence": [
    {
      "type": "action",
      "action": { "type": "motion", "name": "nod" },
      "waitForCompletion": false
    },
    {
      "type": "say",
      "text": "今天天气超棒..."
    }
  ],
  "warnings": []
}
```

### 关键字段说明：
1. **`reply`**：完整的纯文本回复。**100% 保留**，旧版仅使用文字的客户端无需改动即可正常工作；
2. **`messages`（核心）**：**聊天房气泡流**。数组中按先后顺序排列了应当在聊天房中渲染的消息项：
   * `type: "text"`：文本消息气泡，内容见 `text`；
   * `type: "image"`：图片消息气泡，分类见 `imageType`（`meme` 表情包 / `persona` 人设立绘 / `generated` AI生图），图片网络地址见 `fullUrl`，同机本地绝对路径见 `localPath`，图片说明见 `alt`；
3. **`images`**：便捷列表，聚合了本轮回复中产出的所有图片，便于做图库浮窗或画廊展示；
4. **`bondStage`**：当前用户的好感度羁绊阶段（如 `【互信依赖 · 亲近挚友】`），可在桌面端 UI 顶部展示专属羁绊头衔。

---

## 四、 Live2D 客户端侧改造执行指南

客户端可采用 **Webview (HTML/CSS/JS)**、**Electron**、**PyQt/PySide**、**Unity** 或各类型原生 GUI 引擎实现。以下提供通用的核心改造步骤与参考代码。

### 步骤 1：构建桌面端聊天房气泡容器（UI 布局）
在 Live2D 模型旁边（或可折叠抽屉中）添加一个聊天列表容器：
```html
<!-- 聊天室浮窗示例 -->
<div id="chat-room" class="chat-room-container">
  <div class="chat-header">
    <span class="bot-name">鱼豆腐</span>
    <span id="bond-stage-badge" class="bond-badge">初识</span>
  </div>
  <!-- 滚动消息列表 -->
  <div id="message-list" class="message-list"></div>
  <!-- 输入栏 -->
  <div class="chat-input-bar">
    <input id="user-input" type="text" placeholder="对她说点什么…" />
    <button id="send-btn">发送</button>
  </div>
</div>
```

### 步骤 2：多模态消息解析与渲染（JavaScript / TypeScript 示例）

在客户端接收到 `POST /suzu/chat` 的响应后，改用 `data.messages` 进行渲染：

```javascript
/**
 * 处理服务端返回的多模态回复
 * @param {Object} responseData - /suzu/chat 返回的 JSON 数据
 */
function handleChatResponse(responseData) {
  if (!responseData || !responseData.ok) {
    console.error("请求失败", responseData);
    return;
  }

  // 1. 更新好感度羁绊阶段徽章
  if (responseData.bondStage) {
    const badgeEl = document.getElementById("bond-stage-badge");
    if (badgeEl) badgeEl.textContent = responseData.bondStage;
  }

  // 2. 如果客户端支持聊天房模式且服务端下发了 messages 数组
  if (Array.isArray(responseData.messages) && responseData.messages.length > 0) {
    // 遍历消息流，依次按顺序渲染气泡
    responseData.messages.forEach((msg, index) => {
      // 错开轻微延迟（模拟打字节奏感，例如每隔 300ms 弹出下一个气泡）
      setTimeout(() => {
        if (msg.type === "text") {
          appendBubble("bot", msg.text, "text");
        } else if (msg.type === "image") {
          // 图片气泡：优先使用 fullUrl，同机也可使用 localPath (file://)
          const imgUrl = msg.fullUrl || msg.url;
          appendImageBubble("bot", imgUrl, msg.alt, msg.imageType);
        }
      }, index * 300);
    });
  } else {
    // 向下兼容：如果只有 reply 纯文本
    appendBubble("bot", responseData.reply, "text");
  }

  // 3. 执行 Live2D 动作编排（表情、动作、视线）
  if (Array.isArray(responseData.actions)) {
    executeLive2DActions(responseData.actions);
  }
}

/**
 * 添加普通文本气泡
 */
function appendBubble(sender, text, type) {
  const container = document.getElementById("message-list");
  const bubble = document.createElement("div");
  bubble.className = `chat-bubble ${sender}-bubble`;
  bubble.textContent = text;
  container.appendChild(bubble);
  container.scrollTop = container.scrollHeight;
}

/**
 * 添加图片/表情包/生图气泡
 */
function appendImageBubble(sender, src, alt, subType) {
  const container = document.getElementById("message-list");
  const bubble = document.createElement("div");
  bubble.className = `chat-bubble ${sender}-bubble image-bubble sub-${subType}`;

  const img = document.createElement("img");
  img.src = src;
  img.alt = alt || "图片";
  img.loading = "lazy";
  img.className = "chat-embedded-image";
  
  // 点击图片支持放大预览
  img.onclick = () => showImagePreview(src);

  // 加载完成后滚动到底部
  img.onload = () => {
    container.scrollTop = container.scrollHeight;
  };

  bubble.appendChild(img);
  container.appendChild(bubble);
  container.scrollTop = container.scrollHeight;
}
```

### 步骤 3：美化聊天气泡样式（CSS 示例，契合粉粉可爱风格）
```css
/* 聊天房与气泡样式 */
.chat-room-container {
  width: 320px;
  height: 480px;
  background: rgba(255, 255, 255, 0.92);
  backdrop-filter: blur(16px);
  border: 1.5px solid #f2e6f7;
  border-radius: 20px;
  box-shadow: 0 10px 30px rgba(180, 150, 200, 0.18);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}

.chat-header {
  padding: 12px 16px;
  background: linear-gradient(135deg, #fff2f8 0%, #f4f0ff 100%);
  border-bottom: 1px solid #f0e7f6;
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.bot-name {
  font-weight: 700;
  color: #ef77a6;
  font-size: 14px;
}

.bond-badge {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #fff;
  border: 1px solid #ffe0ee;
  color: #ef77a6;
}

.message-list {
  flex: 1;
  padding: 12px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.chat-bubble {
  max-width: 82%;
  padding: 9px 13px;
  border-radius: 14px;
  font-size: 13px;
  line-height: 1.5;
  word-break: break-word;
  animation: popIn 0.2s cubic-bezier(0.18, 0.89, 0.32, 1.28);
}

.user-bubble {
  align-self: flex-end;
  background: linear-gradient(135deg, #ff9fc4 0%, #ef77a6 100%);
  color: #fff;
  border-bottom-right-radius: 4px;
}

.bot-bubble {
  align-self: flex-start;
  background: #fbf7fd;
  border: 1px solid #f0e7f6;
  color: #4a4360;
  border-bottom-left-radius: 4px;
}

/* 图片气泡特殊美化 */
.image-bubble {
  padding: 6px;
  background: #fff;
  border: 1px solid #efe3f5;
}

.chat-embedded-image {
  max-width: 100%;
  max-height: 200px;
  border-radius: 10px;
  display: block;
  cursor: pointer;
  transition: transform 0.16s ease;
}

.chat-embedded-image:hover {
  transform: scale(1.02);
}

.sub-meme .chat-embedded-image {
  max-height: 120px; /* 表情包适度缩小，更精致 */
}

@keyframes popIn {
  0% { opacity: 0; transform: scale(0.9) translateY(6px); }
  100% { opacity: 1; transform: scale(1) translateY(0); }
}
```

### 步骤 4：主动陪伴消息轮询同步（可选，用于桌面主动搭话）
如果桌面端在静默时使用 `POST /suzu/companion/sync` 定时同步心跳，当服务端下发主动搭话（`response.command.text`）或生成了新图片时：
* 客户端可通过定时调用 `GET /suzu/room/messages?since={lastTimestamp}` 拉取新消息增量，并将其同样渲染到聊天气泡列表中，保持双向完全同频！

---

## 五、 改造验证清单

完成客户端代码修改后，可通过以下场景测试确认：
1. **测试表情包触发**：向桌面端发送一段让模型开心/兴奋的消息，确认模型在文字后弹出表情包图片气泡；
2. **测试生活随拍**：向桌面端发送“想看你现在的样子”，确认模型回复文字后弹出人设立绘照片；
3. **测试 AI 实时生图**：向桌面端发送“帮我画一张你坐在草地上的画”，确认服务端通过 Wiro MCP 生成，并在桌面端气泡中成功展示实时生成的渲染图；
4. **测试动作联动**：确认图片与文字渲染时，Live2D 模型的动作、表情依然如期触发。
