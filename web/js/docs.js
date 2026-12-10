/*
 * Pavo2API 接口说明页面模块 (window.PavoPages.docs)
 * 核心职责：
 * 1. 提供左侧吸顶目录导航与滚动联动高亮（不改动 URL hash，避免与顶层 Tab 路由冲突）；
 * 2. 动态展示当前 Base URL、真实 API Key、双引擎模式（无限画布 canvas / 对话 chat）与并发/长连接说明；
 * 3. 详尽说明参考图片 (images)、参考音频 (audios) 格式、/v1/files/upload 用途及 omni_to_video 模式的 creative_prompt_json 穿插 @ 规范；
 * 4. 分组展示 Pavo 原生 API 与 OpenAI 兼容 API（含参数表、响应示例、多语言切换复制代码框）与错误码表。
 */
(function (global) {
  'use strict';

  const { request, toast, escapeHtml, copyText } = global.PavoAPI;

  let containerEl = null;
  let apiKey = '';
  let apiKeyVisible = false;
  let activeLangByEndpoint = {};
  let activeNavId = 'doc-sec-connect';
  let scrollHandler = null;
  let programmaticScrollUntil = 0;

  function maskApiKey(key) {
    if (!key) return '未加载';
    if (key.length <= 10) return '••••••••••';
    return `${key.slice(0, 7)}••••••••${key.slice(-4)}`;
  }

  function getBaseUrl() {
    return window.location.origin;
  }

  function getEndpoints(baseUrl, key) {
    const k = key || 'YOUR_API_KEY';

    return [
      {
        group: 'pavo',
        id: 'pavo-images-generate',
        navLabel: '原生生图接口',
        method: 'POST',
        path: '/v1/images/generate',
        title: 'Pavo 原生生图接口',
        desc: '使用 agnes-image 模型进行文生图或基于参考图的图像编辑，支持同步 JSON 与 SSE 实时进度流（stream: true）。',
        params: [
          ['prompt', 'string', '是', '-', '图像生成提示词（1~20000 字符）'],
          ['ratio', 'string', '否', '"9:16"', '画幅比例：auto / 9:16 / 2:3 / 3:4 / 1:1 / 4:3 / 3:2 / 16:9 / 21:9'],
          ['resolution', 'string', '否', '"hd"', '分辨率：sd (1K) / hd (2K) / uhd (4K)'],
          ['images', 'array', '否', 'null', '参考图片列表，每项支持 URL、data:image/...;base64 或 /v1/files/upload 返回的 {url, meta_data}'],
          ['stream', 'boolean', '否', 'false', '是否以 SSE 流式返回排队、心跳与最终结果'],
          ['account_id', 'integer', '否', 'null', '指定执行的账号 ID，留空则按调度策略自动分配'],
          ['conversation_id', 'string', '否', 'null', '仅在系统切为对话模式 (chat) 时生效；无限画布模式 (canvas) 自动按账号复用与轮换画布'],
        ],
        responseExample: JSON.stringify(
          {
            task_id: 'task_9a8b7c6d5e4f3a2b',
            status: 'completed',
            engine: 'canvas',
            model: 'agnes-image',
            conversation_id: 'cvs_123456',
            canvas_project_id: 'cvs_123456',
            canvas_task_id: 'canvas-image-389200390920640768-75999775',
            elapsed: 8.42,
            heartbeats: 4,
            text: '',
            urls: ['https://cdn.example.com/generated/image_1.png'],
            image_urls: ['https://cdn.example.com/generated/image_1.png'],
            video_urls: [],
            thumbnail_urls: [],
          },
          null,
          2
        ),
        snippets: {
          curl: `curl -X POST "${baseUrl}/v1/images/generate" \\
  -H "Authorization: Bearer ${k}" \\
  -H "Content-Type: application/json" \\
  -d '{
    "prompt": "一只戴着墨镜的橘猫坐在霓虹灯下的咖啡馆窗边，电影质感",
    "ratio": "9:16",
    "resolution": "hd",
    "images": ["https://example.com/cat-ref.jpg"],
    "stream": false
  }'`,
          python: `import requests

resp = requests.post(
    "${baseUrl}/v1/images/generate",
    headers={"Authorization": "Bearer ${k}"},
    json={
        "prompt": "一只戴着墨镜的橘猫坐在霓虹灯下的咖啡馆窗边，电影质感",
        "ratio": "9:16",
        "resolution": "hd",
        "images": ["https://example.com/cat-ref.jpg"],
        "stream": False,
    },
    timeout=300,
)
print(resp.json())`,
          javascript: `const res = await fetch("${baseUrl}/v1/images/generate", {
  method: "POST",
  headers: {
    "Authorization": "Bearer ${k}",
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    prompt: "一只戴着墨镜的橘猫坐在霓虹灯下的咖啡馆窗边，电影质感",
    ratio: "9:16",
    resolution: "hd",
    images: ["https://example.com/cat-ref.jpg"],
    stream: false,
  }),
});
console.log(await res.json());`,
        },
      },
      {
        group: 'pavo',
        id: 'pavo-videos-generate',
        navLabel: '原生视频生成',
        method: 'POST',
        path: '/v1/videos/generate',
        title: 'Pavo 原生视频生成接口',
        desc: '使用 agnes-video-new-flash 模型生成视频，支持 omni_to_video（文生/全能参考，支持图+音频+creative_prompt_json）与 frames_to_video（首尾帧）两种模式。',
        params: [
          ['prompt', 'string', '否', '""', '视频描述提示词（omni_to_video 推荐必填，frames_to_video 可选）'],
          ['mode', 'string', '否', '"omni_to_video"', '生成模式：omni_to_video 或 frames_to_video'],
          ['ratio', 'string', '否', '"auto"', '画幅比例：auto / 9:16 / 16:9 / 1:1 等'],
          ['duration', 'integer', '否', '4', '视频时长（秒，1~60，常用 4 / 5 / 10）'],
          ['resolution', 'string', '否', '"hd"', '视频仅支持默认 "hd"（实际输出 720P，不可切换；sd/hd/uhd 1K/2K/4K 为生图参数）'],
          ['sound', 'boolean', '否', 'true', '是否生成伴随音频'],
          ['images', 'array', '条件必填', 'null', 'frames_to_video 必填（[首帧, 尾帧(可选)]）；omni_to_video 可选参考图（最多 5 张）。支持 URL、data:base64 或 {url, meta_data}'],
          ['audios', 'array', '否', 'null', '仅 omni_to_video 支持：最多 3 段，每段最短 2 秒，总时长最长 12 秒（多段合计不超过 12 秒）；支持 URL、data:audio/...;base64 或 /v1/files/upload 返回对象'],
          ['creative_prompt_json', 'string', '否', 'null', '仅 omni_to_video 有效：多模态穿插 @ 块数组 JSON 字符串；推荐直接按 source_index（1 起）或匹配 images/audios 的 URL 编写，网关会在 canvas 与 chat 模式下自动绑定已上传 COS URL 并补全画布字段'],
          ['conversation_id', 'string', '否', 'null', '仅对话模式 (chat) 生效；无限画布模式 (canvas) 自动复用与整理画布'],
          ['stream', 'boolean', '否', 'false', '是否返回 SSE 流（含 `: ping` 心跳保活）'],
        ],
        responseExample: JSON.stringify(
          {
            task_id: 'task_1f2e3d4c5b6a7980',
            status: 'completed',
            engine: 'canvas',
            model: 'agnes-video-new-flash',
            conversation_id: 'cvs_654321',
            canvas_project_id: 'cvs_654321',
            canvas_task_id: 'canvas-video-389205103133089984-ae531472',
            elapsed: 64.15,
            heartbeats: 32,
            urls: ['https://cdn.example.com/generated/video_1.mp4'],
            video_urls: ['https://cdn.example.com/generated/video_1.mp4'],
            thumbnail_urls: ['https://cdn.example.com/generated/thumb_1.jpg'],
          },
          null,
          2
        ),
        snippets: {
          curl: `curl -X POST "${baseUrl}/v1/videos/generate" \\
  -H "Authorization: Bearer ${k}" \\
  -H "Content-Type: application/json" \\
  -d '{
    "prompt": "参考图片1中的橘猫随音频节奏在霓虹街头跳舞，4K 电影感",
    "mode": "omni_to_video",
    "ratio": "16:9",
    "duration": 5,
    "resolution": "hd",
    "sound": true,
    "images": ["https://example.com/cat.jpg"],
    "audios": ["https://example.com/bgm.mp3"],
    "stream": false
  }'`,
          python: `import json, requests

# omni_to_video 若不传 creative_prompt_json，后端会自动按 [images, text, audios] 组装；
# 若需在文本中自定义 @图 / @音 穿插顺序，只需按 images/audios 顺序传入 source_index（从 1 开始）
# 或填写对应原 URL，网关会自动绑定上传后的 COS URL（canvas 与 chat 模式通用，无需提前手动上传）：
creative_blocks = json.dumps([
    {"type": "text", "content": "让画面主角 "},
    {"type": "image", "source_index": 1},
    {"type": "text", "content": " 配合背景音乐 "},
    {"type": "audio", "source_index": 1},
    {"type": "text", "content": " 的节奏在霓虹街头跳舞"},
], ensure_ascii=False)

resp = requests.post(
    "${baseUrl}/v1/videos/generate",
    headers={"Authorization": "Bearer ${k}"},
    json={
        "prompt": "让画面主角配合背景音乐的节奏在霓虹街头跳舞",
        "mode": "omni_to_video",
        "ratio": "16:9",
        "duration": 5,
        "resolution": "hd",
        "sound": True,
        "images": ["https://example.com/cat.jpg"],
        "audios": ["https://example.com/bgm.mp3"],
        "creative_prompt_json": creative_blocks,
        "stream": False,
    },
    timeout=1500,
)
print(resp.json())`,
          javascript: `const creativePromptJson = JSON.stringify([
  { type: "text", content: "让画面主角 " },
  { type: "image", source_index: 1 },
  { type: "text", content: " 配合背景音乐 " },
  { type: "audio", source_index: 1 },
  { type: "text", content: " 的节奏在霓虹街头跳舞" },
]);

const res = await fetch("${baseUrl}/v1/videos/generate", {
  method: "POST",
  headers: {
    "Authorization": "Bearer ${k}",
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    prompt: "让画面主角配合背景音乐的节奏在霓虹街头跳舞",
    mode: "omni_to_video",
    ratio: "16:9",
    duration: 5,
    resolution: "hd",
    sound: true,
    images: ["https://example.com/cat.jpg"],
    audios: ["https://example.com/bgm.mp3"],
    creative_prompt_json: creativePromptJson,
    stream: false,
  }),
});
console.log(await res.json());`,
        },
      },
      {
        group: 'pavo',
        id: 'pavo-tasks',
        navLabel: '异步任务 /tasks',
        method: 'POST / GET',
        path: '/v1/tasks & /v1/tasks/{task_id}',
        title: '异步任务提交、轮询与取消（长视频推荐）',
        desc: '立即提交任务并返回 task_id，客户端通过 GET /v1/tasks/{task_id} 轮询进度，彻底规避网关或客户端 HTTP 长连接超时；支持 DELETE /v1/tasks/{task_id} 取消任务。',
        params: [
          ['operation_type', 'string', '是', '"image"', '任务类型："image" 或 "video"'],
          ['prompt', 'string', '条件必填', '""', '提示词（image 必填）'],
          ['mode', 'string', '否', '"omni_to_video"', '视频模式：omni_to_video / frames_to_video'],
          ['ratio / resolution / duration / sound', 'mixed', '否', '-', '同 /v1/images/generate 与 /v1/videos/generate'],
          ['images / audios', 'array', '否', 'null', '参考媒体 URL、data:base64 或 upload 返回对象（omni_to_video 参考图最多 5 张；音频最多 3 段、每段最短 2 秒、总时长合计不超过 12 秒）'],
          ['creative_prompt_json', 'string', '否', 'null', '仅 omni_to_video 有效，手动覆盖多模态编排块 JSON 字符串'],
        ],
        responseExample: JSON.stringify(
          {
            submit_response: {
              task_id: 'task_abc1234567890def',
              status: 'queued',
              operation_type: 'video',
              model: 'agnes-video-new-flash',
              created_at: '2026-11-30T07:00:00+08:00',
            },
            poll_response: {
              task_id: 'task_abc1234567890def',
              status: 'completed',
              progress: 100,
              stage: 'completed',
              heartbeats: 9,
              elapsed_seconds: 52.3,
              result: {
                video_urls: ['https://cdn.example.com/generated/video_1.mp4'],
                thumbnail_urls: ['https://cdn.example.com/generated/thumb_1.jpg'],
              },
            },
          },
          null,
          2
        ),
        snippets: {
          curl: `# 1. 提交异步任务
curl -X POST "${baseUrl}/v1/tasks" \\
  -H "Authorization: Bearer ${k}" \\
  -H "Content-Type: application/json" \\
  -d '{"operation_type":"video","mode":"omni_to_video","prompt":"赛博朋克雨夜霓虹街道","duration":5}'

# 2. 轮询任务状态
curl -H "Authorization: Bearer ${k}" "${baseUrl}/v1/tasks/{task_id}"

# 3. 取消任务（可选）
curl -X DELETE -H "Authorization: Bearer ${k}" "${baseUrl}/v1/tasks/{task_id}"`,
          python: `import time, requests

headers = {"Authorization": "Bearer ${k}"}
submit = requests.post(
    "${baseUrl}/v1/tasks",
    headers=headers,
    json={"operation_type": "video", "mode": "omni_to_video", "prompt": "赛博朋克雨夜霓虹街道", "duration": 5},
).json()
task_id = submit["task_id"]

while True:
    status = requests.get(f"${baseUrl}/v1/tasks/{task_id}", headers=headers).json()
    print(status["status"], status["progress"], status["stage"])
    if status["status"] in ("completed", "failed", "cancelled"):
        print(status)
        break
    time.sleep(3)`,
          javascript: `const headers = {
  "Authorization": "Bearer ${k}",
  "Content-Type": "application/json",
};
const { task_id } = await fetch("${baseUrl}/v1/tasks", {
  method: "POST",
  headers,
  body: JSON.stringify({
    operation_type: "video",
    mode: "omni_to_video",
    prompt: "赛博朋克雨夜霓虹街道",
    duration: 5,
  }),
}).then((r) => r.json());

while (true) {
  const task = await fetch(\`${baseUrl}/v1/tasks/\${task_id}\`, { headers }).then((r) => r.json());
  if (["completed", "failed", "cancelled"].includes(task.status)) {
    console.log(task);
    break;
  }
  await new Promise((r) => setTimeout(r, 3000));
}`,
        },
      },
      {
        group: 'pavo',
        id: 'pavo-files-upload',
        navLabel: '媒体文件上传',
        method: 'POST',
        path: '/v1/files/upload',
        title: '媒体文件上传接口',
        desc: '通过 multipart/form-data 上传本地图片或音频到 Pavo 存储，返回可直接复用于 images/audios 参数的 { url, meta_data }。meta_data.purpose 会按当前引擎自动匹配（无限画布默认 ugc_image / ugc_audio；对话模式为 chat_attachment）。',
        params: [
          ['file', 'file (FormData)', '是', '-', '二进制图片或音频文件（如 jpg/png/webp/mp3/wav）'],
          ['account_id', 'integer (Form)', '否', 'null', '可选指定用于上传的账号 ID'],
        ],
        responseExample: JSON.stringify(
          {
            url: 'https://cos-aigc-default.agnes-ai.space/pixa/ugc_image/.../sample.jpg',
            meta_data: {
              original_filename: 'sample.jpg',
              content_type: 'image/jpeg',
              purpose: 'ugc_image',
            },
          },
          null,
          2
        ),
        snippets: {
          curl: `curl -X POST "${baseUrl}/v1/files/upload" \\
  -H "Authorization: Bearer ${k}" \\
  -F "file=@./sample.jpg"`,
          python: `import requests

with open("sample.jpg", "rb") as f:
    resp = requests.post(
        "${baseUrl}/v1/files/upload",
        headers={"Authorization": "Bearer ${k}"},
        files={"file": ("sample.jpg", f, "image/jpeg")},
    )
print(resp.json())`,
          javascript: `const form = new FormData();
form.append("file", fileInput.files[0]);

const res = await fetch("${baseUrl}/v1/files/upload", {
  method: "POST",
  headers: { "Authorization": "Bearer ${k}" },
  body: form,
});
console.log(await res.json());`,
        },
      },
      {
        group: 'openai',
        id: 'openai-models',
        navLabel: '模型列表 /models',
        method: 'GET',
        path: '/v1/models',
        title: 'OpenAI 兼容模型列表',
        desc: '返回当前网关支持的所有模型列表（agnes-image 与 agnes-video-new-flash）。',
        params: [],
        responseExample: JSON.stringify(
          {
            object: 'list',
            data: [
              { id: 'agnes-image', object: 'model', created: 1735689600, owned_by: 'pavo', capabilities: ['image_generation', 'image_editing'] },
              { id: 'agnes-video-new-flash', object: 'model', created: 1735689600, owned_by: 'pavo', capabilities: ['video_generation', 'omni_to_video', 'frames_to_video'] },
            ],
          },
          null,
          2
        ),
        snippets: {
          curl: `curl -H "Authorization: Bearer ${k}" "${baseUrl}/v1/models"`,
          python: `from openai import OpenAI

client = OpenAI(base_url="${baseUrl}/v1", api_key="${k}")
print(client.models.list())`,
          javascript: `const res = await fetch("${baseUrl}/v1/models", {
  headers: { "Authorization": "Bearer ${k}" },
});
console.log(await res.json());`,
        },
      },
      {
        group: 'openai',
        id: 'openai-chat',
        navLabel: 'Chat Completions',
        method: 'POST',
        path: '/v1/chat/completions',
        title: 'OpenAI Chat Completions 兼容接口',
        desc: '兼容标准 ChatGPT 客户端与 OpenAI SDK：自动解析 messages 中的文本与 image_url 多模态图片，根据 model 路由至生图或视频生成并以 Markdown 格式返回结果。支持 stream: true|false（含 `: ping` 保活）。',
        params: [
          ['model', 'string', '否', '"agnes-image"', '模型名：agnes-image（生图）或 agnes-video-new-flash（视频）'],
          ['messages', 'array', '是', '-', '消息数组，支持 string 或 [{type:"text"}, {type:"image_url"}] 多模态结构'],
          ['stream', 'boolean', '否', 'false', '是否以 OpenAI chunk SSE 流返回'],
          ['ratio / resolution / duration / mode / sound / audios', 'mixed', '否', '-', '透传给 Pavo 的扩展生成参数'],
        ],
        responseExample: JSON.stringify(
          {
            id: 'chatcmpl-task_9a8b7c6d5e4f3a2b',
            object: 'chat.completion',
            created: 1764480000,
            model: 'agnes-image',
            choices: [
              {
                index: 0,
                message: {
                  role: 'assistant',
                  content: '![生成图片 1](https://cdn.example.com/generated/image_1.png)',
                },
                finish_reason: 'stop',
              },
            ],
            usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
          },
          null,
          2
        ),
        snippets: {
          curl: `curl -X POST "${baseUrl}/v1/chat/completions" \\
  -H "Authorization: Bearer ${k}" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "agnes-image",
    "messages": [{"role": "user", "content": "画一幅极简线条风格的城市天际线插画"}],
    "stream": false
  }'`,
          python: `from openai import OpenAI

client = OpenAI(base_url="${baseUrl}/v1", api_key="${k}")
resp = client.chat.completions.create(
    model="agnes-image",
    messages=[{"role": "user", "content": "画一幅极简线条风格的城市天际线插画"}],
)
print(resp.choices[0].message.content)`,
          javascript: `const res = await fetch("${baseUrl}/v1/chat/completions", {
  method: "POST",
  headers: {
    "Authorization": "Bearer ${k}",
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    model: "agnes-image",
    messages: [{ role: "user", content: "画一幅极简线条风格的城市天际线插画" }],
    stream: false,
  }),
});
console.log(await res.json());`,
        },
      },
      {
        group: 'openai',
        id: 'openai-images',
        navLabel: 'Images Generations',
        method: 'POST',
        path: '/v1/images/generations',
        title: 'OpenAI Images 兼容接口',
        desc: '兼容 OpenAI Images API，自动将 size（如 1024x1792）映射为 ratio、quality 映射为 resolution，支持 response_format: "url" | "b64_json" 与并发数量 n（1~4）。',
        params: [
          ['model', 'string', '否', '"agnes-image"', '模型名'],
          ['prompt', 'string', '是', '-', '生图提示词'],
          ['n', 'integer', '否', '1', '生成张数（1~4）'],
          ['size', 'string', '否', '"1024x1024"', '尺寸（如 1024x1024 -> 1:1，1024x1792 -> 9:16，1792x1024 -> 16:9）'],
          ['quality', 'string', '否', '"hd"', '画质映射：sd/standard -> sd，hd -> hd，uhd/4k -> uhd'],
          ['response_format', 'string', '否', '"url"', '返回格式："url" 或 "b64_json"'],
          ['stream', 'boolean', '否', 'false', '为 true 时返回任务进度 SSE 流'],
        ],
        responseExample: JSON.stringify(
          {
            created: 1764480000,
            data: [
              {
                url: 'https://cdn.example.com/generated/image_1.png',
                revised_prompt: '一只戴着墨镜的橘猫',
              },
            ],
          },
          null,
          2
        ),
        snippets: {
          curl: `curl -X POST "${baseUrl}/v1/images/generations" \\
  -H "Authorization: Bearer ${k}" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "agnes-image",
    "prompt": "极简建筑摄影，午后阳光斜射混凝土墙面",
    "size": "1024x1792",
    "quality": "hd",
    "response_format": "url"
  }'`,
          python: `from openai import OpenAI

client = OpenAI(base_url="${baseUrl}/v1", api_key="${k}")
img = client.images.generate(
    model="agnes-image",
    prompt="极简建筑摄影，午后阳光斜射混凝土墙面",
    size="1024x1792",
)
print(img.data[0].url)`,
          javascript: `const res = await fetch("${baseUrl}/v1/images/generations", {
  method: "POST",
  headers: {
    "Authorization": "Bearer ${k}",
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    model: "agnes-image",
    prompt: "极简建筑摄影，午后阳光斜射混凝土墙面",
    size: "1024x1792",
    quality: "hd",
    response_format: "url",
  }),
});
console.log(await res.json());`,
        },
      },
    ];
  }

  function getMediaAndCreativeSamples() {
    const mediaFormatJson = JSON.stringify(
      {
        images: [
          'https://example.com/ref-1.jpg',
          'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAA...',
          {
            url: 'https://cos-aigc-default.agnes-ai.space/pixa/ugc_image/.../ref.jpg',
            meta_data: {
              original_filename: 'ref.jpg',
              content_type: 'image/jpeg',
              purpose: 'ugc_image',
            },
          },
        ],
        audios: [
          'https://example.com/bgm.mp3',
          'data:audio/mpeg;base64,//uQxAAA...',
          {
            url: 'https://cos-aigc-default.agnes-ai.space/pixa/ugc_audio/.../bgm.mp3',
            meta_data: {
              original_filename: 'bgm.mp3',
              content_type: 'audio/mpeg',
              purpose: 'ugc_audio',
            },
          },
        ],
      },
      null,
      2
    );

    const creativePromptBlocks = [
      { type: 'text', content: '让 ' },
      { type: 'image', source_index: 1 },
      { type: 'text', content: ' 中的橘猫站在 ' },
      { type: 'image', source_index: 2 },
      { type: 'text', content: ' 的舞台上，跟随 ' },
      { type: 'audio', source_index: 1 },
      { type: 'text', content: ' 的节拍起舞' },
    ];

    const creativeRequestJson = JSON.stringify(
      {
        prompt: '让图1中的橘猫站在图2的舞台上，跟随音频1的节拍起舞',
        mode: 'omni_to_video',
        duration: 5,
        ratio: '9:16',
        resolution: 'hd',
        sound: true,
        images: [
          'https://example.com/cat.jpg',
          'https://example.com/stage.jpg',
        ],
        audios: ['https://example.com/bgm.mp3'],
        creative_prompt_json: JSON.stringify(creativePromptBlocks),
      },
      null,
      2
    );

    return {
      mediaFormatJson,
      creativeBlocksPretty: JSON.stringify(creativePromptBlocks, null, 2),
      creativeRequestJson,
    };
  }

  function getNavGroups(pavoEndpoints, openaiEndpoints) {
    return [
      {
        title: '快速开始与规范',
        items: [
          { id: 'doc-sec-connect', label: '接入信息' },
          { id: 'doc-sec-concurrency', label: '并发与长连接' },
          { id: 'doc-sec-models', label: '模型与参数表' },
          { id: 'doc-sec-media-format', label: '参考媒体与编排格式' },
        ],
      },
      {
        title: 'Pavo 原生 API',
        items: pavoEndpoints.map((ep) => ({
          id: `doc-${ep.id}`,
          label: ep.navLabel,
          method: ep.method === 'POST / GET' ? 'REST' : ep.method,
        })),
      },
      {
        title: 'OpenAI 兼容 API',
        items: openaiEndpoints.map((ep) => ({
          id: `doc-${ep.id}`,
          label: ep.navLabel,
          method: ep.method,
        })),
      },
      {
        title: '参考附录',
        items: [{ id: 'doc-sec-errors', label: '错误码说明' }],
      },
    ];
  }

  async function loadSettings() {
    try {
      const s = await request('/api/admin/settings');
      if (!containerEl) return;
      apiKey = s?.api_key || '';
      renderView();
    } catch (err) {
      if (err && err.status === 401) return;
      toast(err.message || '读取 API Key 失败', 'error');
    }
  }

  function renderEndpointCard(ep) {
    const lang = activeLangByEndpoint[ep.id] || 'curl';
    const code = ep.snippets[lang] || ep.snippets.curl;

    const paramsRows = ep.params.length
      ? ep.params
          .map(
            ([name, type, req, defVal, desc]) => `
            <tr>
              <td class="mono cell-primary">${escapeHtml(name)}</td>
              <td class="mono text-muted">${escapeHtml(type)}</td>
              <td>${req === '是' ? '<span class="badge badge-red">必填</span>' : req === '条件必填' ? '<span class="badge badge-orange">条件必填</span>' : '<span class="badge badge-gray">可选</span>'}</td>
              <td class="mono">${escapeHtml(defVal)}</td>
              <td>${escapeHtml(desc)}</td>
            </tr>
          `
          )
          .join('')
      : '<tr><td colspan="5" class="text-muted">无请求体参数</td></tr>';

    return `
      <article class="card docs-section" id="doc-${ep.id}" style="margin-bottom: 16px;">
        <div class="card-header">
          <div>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
              <span class="badge badge-blue mono">${escapeHtml(ep.method)}</span>
              <code class="mono" style="font-size: 14px; font-weight: 600;">${escapeHtml(ep.path)}</code>
              <span style="font-weight: 600;">${escapeHtml(ep.title)}</span>
            </div>
            <p class="card-desc">${escapeHtml(ep.desc)}</p>
          </div>
        </div>
        <div class="card-body">
          <div class="form-group">
            <div class="form-label">请求参数说明</div>
            <div class="table-wrap" style="box-shadow: none;">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>参数</th>
                    <th>类型</th>
                    <th>是否必填</th>
                    <th>默认值</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>${paramsRows}</tbody>
              </table>
            </div>
          </div>

          <div class="form-group">
            <div class="form-label">调用示例</div>
            <div class="code-block" data-ep-id="${ep.id}">
              <div class="code-header">
                <div class="code-tabs">
                  <button type="button" class="code-tab ${lang === 'curl' ? 'active' : ''}" data-lang="curl" data-ep="${ep.id}">cURL</button>
                  <button type="button" class="code-tab ${lang === 'python' ? 'active' : ''}" data-lang="python" data-ep="${ep.id}">Python</button>
                  <button type="button" class="code-tab ${lang === 'javascript' ? 'active' : ''}" data-lang="javascript" data-ep="${ep.id}">JavaScript</button>
                </div>
                <button type="button" class="btn btn-secondary btn-xs" data-copy-snippet="${ep.id}">复制代码</button>
              </div>
              <pre class="code-pre" id="code-pre-${ep.id}">${escapeHtml(code)}</pre>
            </div>
          </div>

          <div class="form-group">
            <div class="form-label">响应示例 (JSON)</div>
            <div class="code-block">
              <pre class="code-pre">${escapeHtml(ep.responseExample)}</pre>
            </div>
          </div>
        </div>
      </article>
    `;
  }

  function updateActiveNavInDom(targetId) {
    if (!containerEl || !targetId) return;
    activeNavId = targetId;
    containerEl.querySelectorAll('.docs-nav-item[data-target]').forEach((btn) => {
      btn.classList.toggle('active', btn.getAttribute('data-target') === targetId);
    });
  }

  function syncActiveNavOnScroll() {
    if (!containerEl || Date.now() < programmaticScrollUntil) return;
    const sections = Array.from(containerEl.querySelectorAll('.docs-section[id]'));
    if (!sections.length) return;
    const threshold = 140;
    let current = sections[0].id;
    for (const sec of sections) {
      const rect = sec.getBoundingClientRect();
      if (rect.top <= threshold) {
        current = sec.id;
      } else {
        break;
      }
    }
    if (current !== activeNavId) {
      updateActiveNavInDom(current);
    }
  }

  function renderView() {
    if (!containerEl) return;

    const baseUrl = getBaseUrl();
    const v1BaseUrl = `${baseUrl}/v1`;
    const endpoints = getEndpoints(baseUrl, apiKey);
    const pavoEndpoints = endpoints.filter((e) => e.group === 'pavo');
    const openaiEndpoints = endpoints.filter((e) => e.group === 'openai');
    const navGroups = getNavGroups(pavoEndpoints, openaiEndpoints);
    const samples = getMediaAndCreativeSamples();

    containerEl.innerHTML = `
      <div class="docs-layout">
        <!-- 左侧目录菜单 -->
        <aside class="docs-sidebar" aria-label="API 接口目录">
          ${navGroups
            .map(
              (grp) => `
              <div class="docs-nav-group">
                <div class="docs-nav-title">${escapeHtml(grp.title)}</div>
                ${grp.items
                  .map(
                    (item) => `
                    <button
                      type="button"
                      class="docs-nav-item ${activeNavId === item.id ? 'active' : ''}"
                      data-target="${escapeHtml(item.id)}"
                    >
                      <span class="docs-nav-label">${escapeHtml(item.label)}</span>
                      ${item.method ? `<span class="docs-nav-method">${escapeHtml(item.method)}</span>` : ''}
                    </button>
                  `
                  )
                  .join('')}
              </div>
            `
            )
            .join('')}
        </aside>

        <!-- 右侧文档正文 -->
        <div class="docs-main">
          <!-- 1. 接入信息 -->
          <section class="card docs-section" id="doc-sec-connect" style="margin-bottom: 20px;">
            <div class="card-header">
              <div>
                <h3 class="card-title">接入信息</h3>
                <p class="card-desc">以下 Base URL 与 API Key 已自动同步当前站点配置，可直接复制至第三方客户端或代码中使用</p>
              </div>
            </div>
            <div class="card-body">
              <div class="cards-grid-2">
                <div class="form-group">
                  <label class="form-label">API Base URL（原生接口根地址）</label>
                  <div class="input-with-action">
                    <input type="text" class="form-control mono" value="${escapeHtml(baseUrl)}" readonly />
                    <button type="button" class="btn btn-secondary btn-sm" id="docs-copy-origin">复制</button>
                  </div>
                  <div class="form-hint">OpenAI SDK 请填写 <code class="mono">${escapeHtml(v1BaseUrl)}</code> <button type="button" class="btn btn-ghost btn-xs" id="docs-copy-v1">复制 /v1</button></div>
                </div>
                <div class="form-group">
                  <label class="form-label">当前 API Key</label>
                  <div class="input-with-action">
                    <input
                      id="docs-apikey-input"
                      type="text"
                      class="form-control mono"
                      value="${escapeHtml(apiKeyVisible ? (apiKey || '未加载') : maskApiKey(apiKey))}"
                      readonly
                    />
                    <button type="button" class="btn btn-secondary btn-sm" id="docs-toggle-key" title="显示或隐藏 API Key">
                      ${apiKeyVisible ? '隐藏' : '👁 显示'}
                    </button>
                    <button type="button" class="btn btn-primary btn-sm" id="docs-copy-key">一键复制</button>
                  </div>
                  <div class="form-hint">
                    鉴权请求头支持：<code class="mono">Authorization: Bearer &lt;API_KEY&gt;</code> 或 <code class="mono">X-API-Key: &lt;API_KEY&gt;</code>
                  </div>
                </div>
              </div>
            </div>
          </section>

          <!-- 2. 并发与 Docker 长连接说明 -->
          <section class="card docs-section" id="doc-sec-concurrency" style="margin-bottom: 20px;">
            <div class="card-header">
              <div>
                <h3 class="card-title">并发与 Docker 长连接说明</h3>
                <p class="card-desc">高并发排队机制、反向代理防断流保活与长视频最佳实践</p>
              </div>
            </div>
            <div class="card-body">
              <div class="cards-grid-2">
                <div class="alert-box alert-info-box" style="margin-bottom: 0;">
                  <strong>双引擎架构（无限画布 / 对话）与单账号并发 3：</strong>
                  <ul style="margin: 6px 0 0 18px; padding: 0; line-height: 1.7;">
                    <li>默认启用 <strong>无限画布模式（canvas）</strong>：同账号支持真实并发，默认每复用 30 次自动新建画布并每 1～3 次自动整理画布排版；返回体 <code class="mono">conversation_id</code> / <code class="mono">canvas_project_id</code> 为 <code class="mono">cvs_...</code>。可在「系统配置 → 生成与并发配置」切换为对话模式（<code class="mono">chat</code>，每次新建会话）。</li>
                    <li>每个 Pavo 账号默认并发上限为 <strong>3</strong>（可在「Token 管理」单账号覆盖），超额请求自动进入 <strong>FIFO 队列</strong>排队等待，多账号场景失败自动故障切换并记录 <code class="mono">token_failovers</code>。</li>
                  </ul>
                </div>
                <div class="alert-box alert-warning-box" style="margin-bottom: 0;">
                  <strong>SSE 心跳保活 (: ping) 与异步 /v1/tasks 推荐：</strong>
                  <ul style="margin: 6px 0 0 18px; padding: 0; line-height: 1.7;">
                    <li>所有流式接口均附带 <code class="mono">X-Accel-Buffering: no</code> 响应头，并在排队与生成空闲期每隔 15s 发送 <code class="mono">: ping</code> 注释帧防止 Docker/Nginx/CDN 断流。</li>
                    <li>生成时长视频（如 10s 视频耗时 1~5 分钟）建议优先使用异步接口 <code class="mono">POST /v1/tasks</code> + 轮询 <code class="mono">GET /v1/tasks/{task_id}</code>。</li>
                  </ul>
                </div>
              </div>
            </div>
          </section>

          <!-- 3. 模型与参数速查表 -->
          <section class="card docs-section" id="doc-sec-models" style="margin-bottom: 20px;">
            <div class="card-header">
              <div>
                <h3 class="card-title">模型与参数速查表</h3>
                <p class="card-desc">支持模型与核心生成参数取值约定</p>
              </div>
            </div>
            <div class="card-body" style="padding: 0;">
              <div class="table-wrap" style="border: none; box-shadow: none;">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th>项目 / 参数</th>
                      <th>可选值</th>
                      <th>适用范围</th>
                      <th>说明</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr>
                      <td class="mono cell-primary">agnes-image</td>
                      <td class="mono">-</td>
                      <td>生图 / Chat / Images</td>
                      <td>Pavo 图像生成模型，支持文生图与参考图编辑（传入 images）</td>
                    </tr>
                    <tr>
                      <td class="mono cell-primary">agnes-video-new-flash</td>
                      <td class="mono">-</td>
                      <td>视频 / Chat</td>
                      <td>Pavo 视频生成模型，支持文生、全能参考与首尾帧视频</td>
                    </tr>
                    <tr>
                      <td class="mono cell-primary">mode</td>
                      <td class="mono">omni_to_video / frames_to_video</td>
                      <td>视频生成</td>
                      <td><code class="mono">omni_to_video</code> 为文生/全能参考视频；<code class="mono">frames_to_video</code> 为首尾帧视频（需传 images）</td>
                    </tr>
                    <tr>
                      <td class="mono cell-primary">ratio</td>
                      <td class="mono">auto, 9:16, 2:3, 3:4, 1:1, 4:3, 3:2, 16:9, 21:9</td>
                      <td>生图 & 视频</td>
                      <td>画幅宽高比，生图默认 <code class="mono">9:16</code>，视频默认 <code class="mono">auto</code></td>
                    </tr>
                    <tr>
                      <td class="mono cell-primary">resolution</td>
                      <td class="mono">sd (1K) / hd (2K) / uhd (4K)</td>
                      <td>仅生图</td>
                      <td>图片生成清晰度等级，默认 <code class="mono">hd</code>（视频固定默认 <code class="mono">hd</code> / 720P，不支持切换）</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </section>

          <!-- 4. 参考图片/音频格式与 creative_prompt_json 规范 -->
          <section class="card docs-section" id="doc-sec-media-format" style="margin-bottom: 20px;">
            <div class="card-header">
              <div>
                <h3 class="card-title">参考图片 / 音频格式与 creative_prompt_json 规范</h3>
                <p class="card-desc">清晰约定 <code class="mono">images</code>、<code class="mono">audios</code> 的 3 种传参方式及 <code class="mono">omni_to_video</code> 多模态编排结构</p>
              </div>
            </div>
            <div class="card-body">
              <div class="form-group">
                <div class="form-label">一、<code class="mono">images</code> 与 <code class="mono">audios</code> 支持的 3 种传参格式（数组内可混用）</div>
                <div class="table-wrap" style="box-shadow: none; margin-bottom: 12px;">
                  <table class="data-table">
                    <thead>
                      <tr>
                        <th>格式类型</th>
                        <th>示例值</th>
                        <th>网关处理逻辑</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr>
                        <td><strong>1. 公网 URL 字符串</strong></td>
                        <td class="mono">"https://example.com/a.jpg"</td>
                        <td>网关自动下载二进制并完成 Pavo 三步上传（presigned-url → PUT → inspect）</td>
                      </tr>
                      <tr>
                        <td><strong>2. Data URI Base64</strong></td>
                        <td class="mono">"data:image/png;base64,..."</td>
                        <td>网关解码 Base64 后自动上传（音频支持 <code class="mono">data:audio/mpeg;base64,...</code>）</td>
                      </tr>
                      <tr>
                        <td><strong>3. 已上传媒体对象</strong></td>
                        <td class="mono">{"url": "...", "meta_data": {...}}</td>
                        <td>先调用 <code class="mono">POST /v1/files/upload</code> 获取，后续生成请求直接透传，<strong>最快且免重复上传</strong></td>
                      </tr>
                    </tbody>
                  </table>
                </div>

                <div class="code-block">
                  <div class="code-header">
                    <span class="mono" style="font-size: 12px; color: var(--text-muted);">images / audios 传参 JSON 示例</span>
                    <button type="button" class="btn btn-secondary btn-xs" id="docs-copy-media-json">复制示例</button>
                  </div>
                  <pre class="code-pre" id="docs-media-json-pre">${escapeHtml(samples.mediaFormatJson)}</pre>
                </div>
              </div>

              <div class="form-group">
                <div class="form-label">二、不同模式下的媒体约束</div>
                <div class="alert-box alert-info-box" style="margin-bottom: 0;">
                  <ul style="margin: 0 0 0 18px; padding: 0; line-height: 1.7;">
                    <li><code class="mono">generate_image</code>：可选传入 <code class="mono">images</code> 作为参考图/垫图；忽略 <code class="mono">audios</code>。</li>
                    <li><code class="mono">frames_to_video</code>（首尾帧）：<strong>必填</strong> <code class="mono">images</code>（第 1 项为<strong>首帧</strong>，第 2 项为<strong>尾帧</strong>，支持只传首帧）；<strong>不传</strong> <code class="mono">audios</code> 与 <code class="mono">creative_prompt_json</code>。</li>
                    <li>
                      <code class="mono">omni_to_video</code>（文生/全能参考）：可选同时传入 <code class="mono">images</code> 与 <code class="mono">audios</code>，并支持 <code class="mono">creative_prompt_json</code>。
                      <strong>全能参考限制：</strong>参考图片<strong>最多 5 张</strong>；参考音频<strong>最多 3 段</strong>，<strong>每段最短 2 秒</strong>，且所有分段<strong>总时长合计最长 12 秒</strong>（不能超过 12 秒）。
                    </li>
                  </ul>
                </div>
              </div>

              <div class="form-group" style="margin-bottom: 0;">
                <div class="form-label">三、<code class="mono">creative_prompt_json</code> 穿插 @ 块规范（仅 <code class="mono">omni_to_video</code> 有效，画布与会话双引擎通用）</div>
                <p class="form-hint" style="margin-top: 0; margin-bottom: 10px;">
                  <strong>1. 留空默认组装：</strong>不传 <code class="mono">creative_prompt_json</code> 时，网关自动按
                  <code class="mono">[所有图片(source_index=1..N) + 文本块 + 所有音频]</code> 顺序组装并发送。<br />
                  <strong>2. 自定义文本穿插 @ 图 / @ 音（推荐 <code class="mono">source_index</code> 写法）：</strong>
                  将 <code class="mono">{"type":"text","content":"..."}</code> 与 <code class="mono">{"type":"image","source_index":1}</code> / <code class="mono">{"type":"audio","source_index":1}</code> 按期望顺序穿插即可（<code class="mono">source_index</code> 分别对应 <code class="mono">images</code> 与 <code class="mono">audios</code> 的 1-based 下标；也可直接填对应外部 URL）。
                  网关会自动将块中的 URL 绑定为上传后的 Pavo COS 地址，并在无限画布模式下自动补全 <code class="mono">fileName</code> 与音频总序号，调用方<strong>无需提前手动上传</strong>。<br />
                  <strong>注意：</strong>无论使用 <code class="mono">source_index</code> 还是 URL，都必须同时在请求体 <code class="mono">images</code> / <code class="mono">audios</code> 中传入对应素材（以便网关上传并创建画布节点连线）。
                </p>
                <div class="cards-grid-2">
                  <div class="code-block">
                    <div class="code-header">
                      <span class="mono" style="font-size: 12px; color: var(--text-muted);">反序列化后的块数组结构</span>
                      <button type="button" class="btn btn-secondary btn-xs" id="docs-copy-cp-blocks">复制结构</button>
                    </div>
                    <pre class="code-pre" id="docs-cp-blocks-pre">${escapeHtml(samples.creativeBlocksPretty)}</pre>
                  </div>
                  <div class="code-block">
                    <div class="code-header">
                      <span class="mono" style="font-size: 12px; color: var(--text-muted);">实际请求体传参（JSON 字符串）</span>
                      <button type="button" class="btn btn-secondary btn-xs" id="docs-copy-cp-req">复制请求体</button>
                    </div>
                    <pre class="code-pre" id="docs-cp-req-pre">${escapeHtml(samples.creativeRequestJson)}</pre>
                  </div>
                </div>
              </div>
            </div>
          </section>

          <!-- 5. 接口文档：Pavo 原生 API -->
          <div class="toolbar" style="margin-top: 24px;">
            <div class="toolbar-left">
              <h2 class="section-title">Pavo 原生 API</h2>
            </div>
          </div>
          ${pavoEndpoints.map(renderEndpointCard).join('')}

          <!-- 6. 接口文档：OpenAI 兼容 API -->
          <div class="toolbar" style="margin-top: 24px;">
            <div class="toolbar-left">
              <h2 class="section-title">OpenAI 兼容 API</h2>
            </div>
          </div>
          ${openaiEndpoints.map(renderEndpointCard).join('')}

          <!-- 7. 错误码说明 -->
          <section class="card docs-section" id="doc-sec-errors" style="margin-top: 24px;">
            <div class="card-header">
              <div>
                <h3 class="card-title">错误码说明</h3>
                <p class="card-desc">常见 HTTP 状态码与排查处理建议</p>
              </div>
            </div>
            <div class="card-body" style="padding: 0;">
              <div class="table-wrap" style="border: none; box-shadow: none;">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th>HTTP 状态码</th>
                      <th>含义</th>
                      <th>常见原因与处理建议</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr>
                      <td class="mono text-green">200</td>
                      <td>请求成功</td>
                      <td>任务执行成功或流式连接建立成功</td>
                    </tr>
                    <tr>
                      <td class="mono text-orange">400</td>
                      <td>请求参数错误</td>
                      <td>如 <code class="mono">frames_to_video</code> 未传 images、提示词为空或媒体格式无效</td>
                    </tr>
                    <tr>
                      <td class="mono text-orange">401</td>
                      <td>未授权 / 鉴权失败</td>
                      <td>API Key 缺失或错误，请检查 Authorization / X-API-Key 请求头</td>
                    </tr>
                    <tr>
                      <td class="mono text-orange">404</td>
                      <td>资源不存在</td>
                      <td>查询或取消的 <code class="mono">task_id</code> 不存在或已被清理</td>
                    </tr>
                    <tr>
                      <td class="mono text-orange">422</td>
                      <td>参数格式校验失败</td>
                      <td>请求体 JSON 字段类型或取值范围不符合接口要求（如 duration 超出 1~60）</td>
                    </tr>
                    <tr>
                      <td class="mono text-muted">499</td>
                      <td>任务已取消</td>
                      <td>客户端主动断开或管理员通过后台/接口取消了排队或执行中的任务</td>
                    </tr>
                    <tr>
                      <td class="mono text-red">502</td>
                      <td>上游接口异常</td>
                      <td>上游 Pavo 返回错误、Token 失效或网络流传输中断（已尝试自动故障切换）</td>
                    </tr>
                    <tr>
                      <td class="mono text-red">503</td>
                      <td>无可用账号</td>
                      <td>账号池为空、所有账号已过期或因连续报错被自动封禁，请在「Token 管理」处理</td>
                    </tr>
                    <tr>
                      <td class="mono text-red">504</td>
                      <td>执行或排队超时</td>
                      <td>超过系统配置的排队等待超时或图片/视频生成超时，可在「系统配置」调大阈值</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </section>
        </div>
      </div>
    `;

    bindEvents(endpoints, samples);
  }

  function bindEvents(endpoints, samples) {
    if (!containerEl) return;
    const baseUrl = getBaseUrl();

    containerEl.querySelectorAll('.docs-nav-item[data-target]').forEach((navBtn) => {
      navBtn.addEventListener('click', () => {
        const targetId = navBtn.getAttribute('data-target');
        const targetEl = targetId ? containerEl.querySelector(`#${targetId}`) : null;
        if (targetEl) {
          programmaticScrollUntil = Date.now() + 800;
          updateActiveNavInDom(targetId);
          targetEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
      });
    });

    if (scrollHandler) {
      window.removeEventListener('scroll', scrollHandler);
    }
    scrollHandler = () => syncActiveNavOnScroll();
    window.addEventListener('scroll', scrollHandler, { passive: true });

    containerEl.querySelector('#docs-copy-origin')?.addEventListener('click', () => {
      copyText(baseUrl, 'Base URL 已复制');
    });

    containerEl.querySelector('#docs-copy-v1')?.addEventListener('click', () => {
      copyText(`${baseUrl}/v1`, 'OpenAI Base URL (/v1) 已复制');
    });

    containerEl.querySelector('#docs-toggle-key')?.addEventListener('click', () => {
      apiKeyVisible = !apiKeyVisible;
      const input = containerEl.querySelector('#docs-apikey-input');
      const btn = containerEl.querySelector('#docs-toggle-key');
      if (input) input.value = apiKeyVisible ? (apiKey || '未加载') : maskApiKey(apiKey);
      if (btn) btn.textContent = apiKeyVisible ? '隐藏' : '👁 显示';
    });

    containerEl.querySelector('#docs-copy-key')?.addEventListener('click', () => {
      if (!apiKey) {
        toast('API Key 尚未加载完成', 'warning');
        return;
      }
      copyText(apiKey, 'API Key 已复制');
    });

    containerEl.querySelector('#docs-copy-media-json')?.addEventListener('click', () => {
      copyText(samples.mediaFormatJson, 'images / audios 示例已复制');
    });

    containerEl.querySelector('#docs-copy-cp-blocks')?.addEventListener('click', () => {
      copyText(samples.creativeBlocksPretty, 'creative_prompt_json 结构已复制');
    });

    containerEl.querySelector('#docs-copy-cp-req')?.addEventListener('click', () => {
      copyText(samples.creativeRequestJson, '完整请求体示例已复制');
    });

    containerEl.querySelectorAll('.code-tab[data-ep][data-lang]').forEach((tabBtn) => {
      tabBtn.addEventListener('click', () => {
        const epId = tabBtn.getAttribute('data-ep');
        const lang = tabBtn.getAttribute('data-lang');
        if (!epId || !lang) return;
        activeLangByEndpoint[epId] = lang;

        const block = containerEl.querySelector(`.code-block[data-ep-id="${epId}"]`);
        block?.querySelectorAll('.code-tab').forEach((b) => {
          b.classList.toggle('active', b.getAttribute('data-lang') === lang);
        });

        const ep = endpoints.find((e) => e.id === epId);
        const pre = containerEl.querySelector(`#code-pre-${epId}`);
        if (ep && pre) {
          pre.textContent = ep.snippets[lang] || ep.snippets.curl;
        }
      });
    });

    containerEl.querySelectorAll('button[data-copy-snippet]').forEach((copyBtn) => {
      copyBtn.addEventListener('click', () => {
        const epId = copyBtn.getAttribute('data-copy-snippet');
        const ep = endpoints.find((e) => e.id === epId);
        if (!ep) return;
        const lang = activeLangByEndpoint[epId] || 'curl';
        copyText(ep.snippets[lang] || ep.snippets.curl, '示例代码已复制');
      });
    });
  }

  global.PavoPages = global.PavoPages || {};
  global.PavoPages.docs = {
    render(container) {
      containerEl = container;
      renderView();
      loadSettings();
    },
    unmount() {
      if (scrollHandler) {
        window.removeEventListener('scroll', scrollHandler);
        scrollHandler = null;
      }
      containerEl = null;
    },
  };
})(window);
