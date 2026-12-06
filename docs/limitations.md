# 已知限制与失败模式

本文档对应规范 §14，并逐条标注当前代码的处理方式。

## 输入侧

| 情况 | 行为 | 退出码 |
| --- | --- | --- |
| 真正的 DRM（`EncryptedKey` 或非字体 `CipherReference`） | `book.unsupported` 非空 → `UnusableBook` | 3 |
| 仅字体混淆（`encryption.xml` 里只有 font） | 正常朗读，`inspect` 里报告 `obfuscated_fonts` | 0 |
| 图片型 EPUB（扫描书） | 惰性检测在 `load_book` 中被强制触发，无法提取文本 | 3 |
| 非 zip / 损坏文件 | `epubx.open_book` 抛错 → `UnusableBook` | 3 |
| 全文无正文块 | `no narratable text blocks in any spine document` | 3 |

## 文本提取的已知偏差

- epubx 0.2.3 会把 `<h1>` 同时发成 `paragraph` + `heading` 两块；`ingest/loader.py` 会丢弃紧邻同文的 paragraph 副本。若上游修复了这一点，去重逻辑是 no-op。
- 表格、列表、preformatted 会被当作正文朗读（把单元格文本串起来）。复杂表格的朗读体验有限。
- `<math>`、`<figure>`、`page_break`、脚注引用块默认静默；脚注正文仍保留在 spine 顺序里。
- CJK 之外的语言未做专门处理：`segment` 依赖中文句末标点，英文文本仍能分段，但打包粒度会偏大。
- 分章否决器（`dominant_chapter` / `oversized_chapter` / `tiny_median_chapter`）会沿 nav → outline → spine 逐级降级，并把拒绝原因写进 `chapters.rejected`（`inspect --json` 可见）。
- 前/后辅文（目录、序言、版权、后记…）默认**不合成**；`--include-front-matter` 打开。stub 阈值 300 字符，见 `ingest/classify.py`。
  - 目录、版权页、扉页、书名页等明确非阅读页在全书任意位置都跳过，1–2 章的短书也不例外；标题按子串匹配，首段必须**以标记开头**才算命中，正文里提到“目录/版权”不会导致整章被跳过。
  - `书目`、`参考文献` 只受后置窗口（默认末 1 章）规则约束：中段出现时按正文合成，只有落在窗口内才跳过。
  - stub 与前言/后记等窗口规则只对 3 章以上的书生效，避免整本短书被 300 字阈值全部吃掉；若分类后全书都被标为 skippable，会清空标记保留至少一章，避免 `run` 因“nothing was synthesized”退出码 2。
- 分段以段落为边界：短段不会与下一段合并，因此对话体、诗歌或大量单句成段的书会产生很多明显短于
  `target_chars`（默认 90 字）的段。样书实测 21,911 字 → 469 段，约 47 字/段。每个非标题分段是一次
  TTS 调用；HTTP 后端按分段发请求，30 万字书约 6k 次请求，需要端点承受这个请求量，停顿听感也会更碎。
  目前没有公开的 `--target-chars` CLI 选项；手工调整时修改 `SegmentPolicy.target_chars`（不要超过
  `hard_max_chars=300`），并注意这会改变分段与缓存键。

## 合成侧

- `--tts fake` 产生**纯静音**，因此 loudnorm 自动关闭（`allow_loudnorm=False`）。e2e/CI 全部走这条路径。
- `--tts kokoro` 需要 `pip install 'epub2m4b[kokoro]'`（kokoro 0.9.4 + `misaki[zh]` 0.9.4）；kokoro 要求 Python < 3.13，宿主 Python 更新时用 `Dockerfile.kokoro`（3.12）。已在容器内跑通端到端（见 `docs/benchmarks.md` 的 Spike 2），纯 CPU 速度慢。
- `--tts openai_compat` 依赖用户自备的 OpenAI 兼容 `/v1/audio/speech` 端点，默认 `http://127.0.0.1:8000/v1`；WAV 响应由 ffmpeg 解码重采样到 24 kHz mono。
- 采样数以 FLAC STREAMINFO 回读为准；不一致 → 段标 `failed`，绝不按文件大小推断。
- 每段最多 `--max-retries` 次（默认 3），仍失败则标 `failed` 并继续；`run` 默认以退出码 2 结束，`--allow-incomplete` 会封装已完成部分但仍返回 2（ADR-018）。
- **`failed` 不是终态**：下一次 `run` 会自动重试失败段，因此"引擎临时故障 → 修复 → 重跑"可以完成整本书。
- 全书零完成段时不会产出空 M4B，直接退出码 2。
- 网络/本地引擎不可用（import 失败、连不上端点）→ 退出码 4。

## 缓存与状态

- 段缓存键 = `sha256(text + NUL + synth_fingerprint)`；`synth_fingerprint` 包含 backend / model_id / model_version / voice / rate / sample_rate / AUDIO_FORMAT_VERSION。
- 已存在的缓存 FLAC 直接复用，所以"换 voice 再换回来"是零合成；但上一次运行覆盖过输出文件时会重新封装一次。
- 段文件丢失或采样数不符 → 该段自动回到 `pending`。
- `status` 会标出 artifact 文件已被删除的情况（文本 `MISSING`，JSON `output.missing`），
  此时重跑会重新封装而不是报"最新"。产物的大小与 SHA-256 均入库，外部修改即使保持文件大小
  不变也会触发重新封装；旧版本产物没有摘要，首次重跑会重建一次。
- `cache size` 查看缓存占用；`cache verify [--prune]` 检查/删除损坏 FLAC；`cache prune --unused`
  清理当前数据库不再引用的段文件；`--older-than DAYS` 按修改时间清理，支持 `--dry-run`。
  缓存是内容寻址的，多个 `SOUNDBOOK_HOME` 共用缓存时不要使用 `--unused`。
  清理只处理真正的 `xx/*.flac` 文件，忽略悬空符号链接，不跟随目录链接。
- `work/<book_id>/` 是每本书的封装临时目录，成功后自动删除；启动 `run` 时也会清理旧版本
  留在共享 `work/` 根目录的临时文件。失败或 SIGKILL 留下的目录会一直保留（用于排查），
  `cache size` 会显示其占用，`cache prune-work [--dry-run]` 才会真正删除（需持有全局合成锁）。
- 书级锁 = `SOUNDBOOK_HOME/locks/<book_id>.lock`，在写库前非阻塞获取；两个进程同时跑同一本书时第二个以退出码 1 明确报错。
- 全局合成锁 = `SOUNDBOOK_HOME/locks/synthesis.lock`，`run` 全程持有；因此不同书也不并行，
  `cache prune` 与 `cache verify --prune` 期间会拒绝启动 `run`（退出码 1）。只读查询不受影响。
- 中断（SIGKILL）后已 `done` 的段不会丢；运行中的段在下次 `run` 时重做。

## 封装侧

- EPUB 的作者、出版社、出版日期和描述会尝试写入 M4B 元数据；`artist` 优先取 `dc:creator` 的
  `role=aut`，日期规范化为 `YYYY-MM-DD`。ffmpeg 的 `ipod` muxer 不支持 publisher atom，
  所以部分播放器不会展示出版社；旧 artifact 首次重跑会因元数据指纹新增而重新封装，但不重做 TTS。
- loudnorm 两遍法在静音或测量不可用时降级为"loudnorm 关闭 + 警告"，不会产出坏文件。
- 章节时间轴只累加整数采样数，最后换算毫秒；段 FLAC 固定 24 kHz mono，时间轴与静音文件
  一律按 24 kHz 计算，`AudioPolicy.sample_rate` 只负责成品 M4B 的最终重采样
  （`-ar` / loudnorm `aresample`）。封装后立即用 `ffprobe` 复核章节起点（容差 150 ms），
  偏差以 warning 输出。
- 封面以 `attached_pic` 复制进 M4B；无封面时纯音频。
- 磁盘预检分两处，各自对着自己写入的文件系统：缓存侧在合成前检查`待合成字数 × 5800 × 1.3`
  （`~/.cache/soundbook/audio`），封装侧在打包前检查`已完成字数 × 1778 × 1.3`（输出目录所在挂载）。
  不足 → 退出码 5。全缓存命中的重跑只走封装侧检查。
- `doctor` 的低空间（< 512 MB）只打印 WARN；真正的判定权在 per-book 精确预检，避免小书被
  粗略阈值误伤。
- 输出文件按规范化绝对路径加锁；不同书籍若尝试覆盖同一已有 artifact 会被拒绝，需显式
  `--overwrite`。同一 EPUB 修改后重新运行属于正常流程，会允许替换旧 artifact。
- 输出路径上已存在、且数据库没有对应 artifact 记录的文件（例如用户自己的 `notes.txt`）
  一律拒绝覆盖，需显式 `--overwrite`。上一轮封装成功但入库失败时也属于这种情况：
  M4B 已完整生成但未入库，重跑需一次 `--overwrite`。
- 数据库使用 SQLite `PRAGMA user_version` 管理 schema 迁移；连接旧版本数据库时自动执行已注册迁移。
- 本实现不处理"同一本书多版本输出"的并发写，仅依赖输出文件的原子 rename。

## 明确的非目标（v0）

- 不做 OCR、不做 GUI、不做在线服务。
- 不做流式边下边播。
- 不重新分发任何受版权保护的文本；用户自行负责输入 EPUB 的合法性。
