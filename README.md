# Video Studio

短剧跨地区本地化工作台。按项目管理整部剧的分集素材、目标市场、制作任务和成片。

浏览器首页是短剧项目工作台。点击「新建短剧」输入剧名，进入项目后上传分集视频并保存目标国家和语言。项目和视频默认存放于本机工作区的 `.studio-data`，也可由部署方指定 `STUDIO_DATA_DIR`。工作台使用 FFprobe 校验上传的视频，单文件上限为 1 GB。项目准备流程独立于模型账号和编排服务。

「分集交付」可逐段审阅分镜、调整译文、编辑提示词及生成视频。普通对白在对应的镜头组内按顺序安排，具体开口与停顿由视频模型决定。页面按生成时间给出对白估时提醒，仍可提交预计超时的段落。生成后保留整段音画，预览和整集拼接沿用各段选中版本的实际时长。

在「素材与目标」保存并交给 Agent 后，工作台在视觉模型连接好时解析原片。角色基础形象与服装变体分别建档。疑点可对照原片归属，图片定稿可选 Seedream 或 GPT Image。角色先核准基础肖像，再以肖像和原片服装证据制作各套定妆图。工作台侧栏「模型配置」和独立模型配置页均可设置视觉识别、图片定稿、音画生成和原片转写。制作总览的「制作模型」也能进入相同配置。

制作总览区分原片镜头和音画生成任务。可以在提交前切换 Seedance 2.0（4–15 秒）和 2.5（4–30 秒），重新查看各段覆盖的原片镜头、造型及目标语言台词。系统优先提取原片内嵌文本字幕；含音轨且缺少文本字幕时调用带时间戳的转写接口。视觉模型提供机位、动作和角色记录，已核准定稿用作视频参考。方舟账户要求人像预登记时，可在定稿页面绑定对应的 asset:// 地址。每个视频任务直接生成对白、环境声和画面。整集拼接在本地完成，保留选中版本的音轨，拼接成功即可下载。

逐镜分析按镜头长度取帧，通常每镜 5–16 帧。较长镜头按约 0.65 秒间距增加采样，已知硬切前后优先取帧。每镜的截图排成带原片时间的网格，作为一张图片发送给视觉模型。

原本地初选的未出图计划升级为待解析，已有付费制作记录作为历史版本保存。服务连接和任务进度存放在数据目录中，备份时应保留整个目录和 `media.key`。工作台进程须在制作期间运行，重启后会恢复已提交的任务。

## 启动模型配置界面

本地工作台使用 Python 3.12+、FFmpeg、uv 和 Node.js 22.12+。独立的跨集台词返修流程另使用 PostgreSQL 和 Temporal。


```sh
uv sync --locked
npm --prefix web ci
npm --prefix web run build

export STUDIO_DATABASE_URL='postgresql://localhost/video_studio'
# 首次部署时生成并妥善保存这把密钥。管理端与 Worker 使用同一把密钥。
export STUDIO_SECRET_KEY="$(uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
uv run python -m video_studio init
uv run python -m video_studio admin
```

先创建连接串指向的数据库，再打开 [模型配置页](http://127.0.0.1:8765/settings/models)。选择 OpenAI Responses 或 OpenAI-compatible Chat Completions，填写接口基地址、模型 ID 和密钥，测试后保存。文本连接测试会发送一条固定测试请求，验证接口能返回可解析的决策。模型请求失败时，任务保留已完成的解析进度，并显示失败环节、模型、协议，以及可用的供应商状态码、请求 ID 或输出校验错误。若镜头带参考帧，模型还需支持图片输入。Chat Completions 端点需支持 JSON mode。

密钥加密存入 PostgreSQL。页面只读取配置和密钥状态。保存后 Worker 在下一次分析时读取新配置。同一端点和协议下，密钥留空会保留原密钥。当前管理端绑定本机回环地址，适合本机配置。

## 运行跨集返修样例

连接 Temporal 后在独立终端启动 Worker。默认地址是 `127.0.0.1:7233`，可通过 `STUDIO_TEMPORAL_ADDRESS` 和 `STUDIO_TEMPORAL_NAMESPACE` 指定。Worker 使用与管理端相同的数据库和密钥。样例可用固定决策数据在本地运行，也可用页面保存的模型。

```sh
# 终端一，保留上述数据库和密钥配置
STUDIO_LLM_FIXTURE=examples/decisions.json uv run python -m video_studio worker
```

```sh
# 终端二，使用同一数据库和 Temporal 地址
uv run python -m video_studio import-market examples/us_market.json
uv run python -m video_studio revise examples/change_amount.json
REVISION_ID='替换为上一条命令返回的修订 ID'
uv run python -m video_studio show "$REVISION_ID"
uv run python -m video_studio review "$REVISION_ID" approve --by local-editor --lines examples/approved_lines.json
uv run python -m video_studio wait "$REVISION_ID"
```

样例把第 1 集的借款额从 4 万美元改为 6 万美元。审批时一并提交受影响的第 2 集台词。流程保存新的市场版本，并按依赖写入两集的配音、口型、字幕、画内字和合成任务。状态 `queued` 表示补产任务已落库。配音、转绘和成片生成的执行器是后续接入项。

## 测试

```sh
uv run python -m unittest discover -s tests -v
```

设置 `STUDIO_TEST_DATABASE_URL` 可额外运行依赖 PostgreSQL 和 Temporal 的集成测试。使用独立测试数据库。集成测试会启动本地 Temporal 进程，若已有 CLI，可通过 `STUDIO_TEST_TEMPORAL_CLI` 指定其路径。

## 整剧制作 Agent

在「短剧项目」中新建短剧，在「素材与目标」上传分集、选择国家和语言，点「保存并交给 Agent」。制作总览显示当前任务与下一步操作；可稍后打开「连接视觉模型」抽屉保存配置并继续。「测试视觉识别」使用本机生成的色块图验证看图能力。本机工作台可直接保存加密的模型配置，已有 PostgreSQL 部署沿用原设置。豆包 Seed 在自动模式下最多并行解析 3 集。模型直接读取分集视频，返回资产和出场时间线。工作台根据这些时间从本地原片截图，并把出场记录关联到原片镜头。有有效定位框时裁切，只有出场时间时展示整帧。Agent 先用视觉和名称证据归并资产，存疑时把最多 3 个候选及待核对资产的原片片段提交给视觉模型。达到自主尝试上限后，可在资产页按片段对照并指定归并结果。可以在模型设置中切换为抽帧识别。已完成部分解析的版本沿用原有模式。计划中的出场证据可按集、片段和时间对照原片，也可在任意原片帧框选补录。

视觉计划中，同一角色的服装造型引用同一个身份编号。发现归属疑点时，Agent 会比对相邻帧和全剧资产参考，可确认已有资产、登记新造型或继续取证。在「素材与目标」可设置每项疑点的自主尝试上限（1 至 10 次，默认 3 次）。定稿阶段先核准基础角色，随后以该角色图和原片造型证据生成变体。再次出现的同一造型复用已有图；同一片段内识别出的换装会在对应取样时刻分开提交视频。视觉模型对成片逐段抽检三个时刻。发现疑点后会追加取样，发现具体偏差时可带修正要求重新生成涉及该镜头的音画任务。重做后再次验片，尝试次数随镜头保存。达到上限仍未解决时，证据页或成片复核页会显示已用次数、取样帧及判断依据，等待人工指令。整剧交付仍需最终确认。抽样覆盖和人工确认均不等同于零漏检保证。

在「模型配置 → 视觉识别」可设置文本输出上限（默认 8192 tokens）、币种及每百万输入和输出 tokens 的单价。「调用与费用」展示所有文本模型请求的用量、状态和按调用时单价估算的费用。制作总览提供当前版本的账本。历史调用没有供应商用量回执时无法补算。
