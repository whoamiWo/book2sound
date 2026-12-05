# 决策记录（ADR）

格式：**只追加，不删改**。每条记录"决定 + 理由 + 影响"。编号与《中文 EPUB → 带章节 M4B 生成器 · 最终方案 v4》第 2 节连续。

---

## ADR-001 赛道：做生成器，不做播放器

播放器侧已有成型项目，切换成本高、稳定性难超越；生成器的"中文 EPUB 分章 + 可恢复离线生成"仍有空白。

**影响**：产物交给 Apple Books / VLC / mpv / 任何支持章节的播放器。

## ADR-002 形态：CLI 优先，单进程 + SQLite

不引入 FastAPI / Celery / Redis。原方案在同一份文档里既说"CLI 优先"又说"FastAPI 编排层"，二者冲突，以 CLI 为准。

## ADR-003 TTS 基线：Kokoro 默认，CosyVoice 经 `openai_compat`

Kokoro 默认（CPU 可跑，进程内）；CosyVoice 3 通过 `openai_compat` 由用户自备端点。理由：v0 必须让任何人在任何机器上跑通全链路，GPU 不能是前置条件。

## ADR-004 状态粒度：book → chapter → segment

segment 是最小重试与最小失效单位。章级重试在 CPU 上意味着几十分钟白跑。

## ADR-005 中间音频格式：段 = FLAC（24 kHz mono 16-bit），无章/全书中间文件

成品 = AAC 64k。段文件是续跑缓存必须常驻，任何额外中间层都叠加峰值占用。30 万字书峰值估算 ≈ 2.1–2.4 GB。

## ADR-006 写序：先落盘并 fsync，再改 DB 状态

反向（先写 DB）会在崩溃后留下"DB 说 done、文件半截"，不可自愈。

**实现**：`util/atomic.py` 写 `.tmp` → `fsync` → `os.replace`；`db.mark_done()` 只在此之后调用。

## ADR-007 指纹失效：`audio_key = sha256(tts_input_text ‖ synth_fingerprint)`

`synth_fingerprint` 纳入 `(backend, model_id, model_version, voice, rate, sample_rate, audio_format_version)`，**不含 `pipeline_version`**。

理由：否则改清洗规则或换音色重跑，旧段仍 `done`，产出混着新老规则且"看起来成功"。

## ADR-008 不内建爬虫 / 书源

法律风险与维护成本都不划算，且不服务于"EPUB 进 M4B 出"这条链路。

## ADR-009 许可证：Apache-2.0

专利授权对下游友好。ffmpeg 通过 `subprocess` 调用，属独立进程聚合，不改变本项目许可证；Docker 镜像内 ffmpeg 组件须单独声明其 GPL/LGPL 许可。

## ADR-010 遥测：无

默认不发任何网络请求（`openai_compat` 只在用户显式指定 `--tts openai` 时联网）。

## ADR-011 自建而非给 audiblez 提 PR

audiblez（Kokoro + ebooklib、逐章 WAV）在中文场景缺三件事——fragment 级分章、段级续跑、参数变更最小重算；三者都要求重写其数据模型（从"逐章 WAV"改为"段级状态库"），不是一个 PR 的体量。**对外口径**：不贬低竞品，只发布可复现的对比，并在 README 致谢其 ffmpeg 参数思路。

## ADR-012 分段确定性

分段 = `f(clean_text, SegmentPolicy)` 纯函数，不读运行时状态。任何"自适应"只能产出建议，不能改变边界。理由：边界一变，续跑与缓存全部失效。

## ADR-013 段音频内容寻址

`audio_key = sha256(tts_input_text ‖ synth_fingerprint)`。局部文本改动只重合成真正变化的段；跨书相同句子（如"第一章"）天然复用；失效逻辑从"级联置 pending"简化为"key 不存在即合成"。

---

## ADR-014 命名：发行名 `epub2m4b`，import 包 `soundbook`

PyPI 上 `soundbook` 已被占用（0.0.4，erfansamandarian，2024-06），且其 CLI 命令也叫 `soundbook`（`soundbook --url ...`），在用户机器上会真的撞命令。

- 发行名（PyPI）：`epub2m4b`
- CLI 命令：`epub2m4b`
- 内部 import 包：`src/soundbook/`（私有，不对外暴露）
- 环境变量前缀：`SOUNDBOOK_HOME` / `SOUNDBOOK_CACHE_DIR`（不与对方冲突）
- 项目目录：`/home/who/soundbook` 不变

**影响**：`pyproject.toml` 写 `name="epub2m4b"`、`[project.scripts] epub2m4b="soundbook.cli:main"`；所有文档示例统一为 `epub2m4b`。发布前仍须用 `curl -s https://pypi.org/pypi/epub2m4b/json` 二次确认。

## ADR-015 分章锚点：优先 `Block.attributes["dom_ids"]`，lxml 二次解析作兜底

**对 v5 计划 C2 的事实更正（2026-11-19，实测 `epub-extended==0.2.3`）**：`Block.id` 确实是位置式 `"c0000/b0003"`，但 block 的 `attributes["dom_ids"]` **暴露了该 block 拥有的全部 DOM id**（`epubx/content.py:_claim_stray_ids`：未直接落在 block 元素上的 id 会被归给最近的祖先 block）。因此 6.1 的"结局 A"实际可用，无需对每个 anchor 都做 lxml 重解析。

决定（三级，全部记录到 `chapters.rejected` / `inspect` 输出）：

1. **A（首选）**：用 `dom_ids → block ordinal` 索引解析 `href#anchor`。
2. **B（兜底）**：A 区没有该 anchor 时，用 lxml 直接解析 `book.resource(spine_href).read()` 得到的字节，取 `//*[@id]` 出现顺序，与 epubx block 序列按"归一化后 20 字前缀"对齐。
3. **C（降级）**：仍对不齐时，在该 `href` 文件内按 nav 标题文本匹配 heading block，把原因写进 `rejected`。**绝不允许静默退化成"整文件当一章"**。实现细节见 ADR-020（2026-11-20 修订：匹配规则、理由取值与 B 级 4 字约束以 ADR-020 为准）。

`spine_href` 一律使用 `book.spine` 的原始相对路径（不用 `ch.id`）；跨文件边界靠 `spine_href` 区分。

## ADR-016 音频 I/O：soundfile 不可用，改用 ffmpeg + FLAC STREAMINFO

v5 计划 §3.9 把 spike 3 降级为安装检查：`soundfile` 不可用则段音频直接走 ffmpeg 子进程。

本机实测（2026-11-19）：Python 3.14 + 当前索引下 `soundfile` 依赖 `numpy`，下载反复中断；而 ffmpeg 是硬依赖（concat + AAC）。因此：

- 段音频写入：Python 生成 PCM → `ffmpeg -f s16le` 转 FLAC。
- 段采样数校验：直接解析 FLAC `STREAMINFO` 的 36-bit total-samples 字段（`util/audio.flac_total_samples`），精确且零依赖，比 `soundfile.info().frames` 更快。
- `soundfile` 不再列入核心依赖；`numpy`/`torch` 只在 `[kokoro]` extra。

**影响**：少两个重依赖；代价是每段多一次极短的 ffmpeg 进程（fake 路径下每段 <10 ms）。

## ADR-017 章节时间轴：标题前置静音归上一章

- 第 0 章**无**前置静音，`START(ch0) = 0`。
- 第 N（N>0）章标题前插 1200 ms 静音；`START(chN)` = 该章标题音频第一个采样点，**不含**前置静音。
- 因此第 N 章的 `[START(chN), END(chN))` 区间天然包含"下一章标题前的 1200 ms"。
- 最后一章末尾补 1200 ms，`END(last)` = 全书总时长。
- 时间戳只由整数 `n_samples` 累加，最后一步 `round(1000 × Σsamples / 24000)`；禁止逐段取整累加。

理由：否则每章开头先播 1.2 s 静音，且 `ffprobe` 偏差校验会整章偏 1200 ms。

## ADR-018 失败段可在下一次运行重试，不是终态

规范 §5 把 segment 定义为最小重试单位。初版实现把 `failed` 当成终态：
`pending_segments()` 只取 `status='pending'`，导致"引擎临时故障 → 修复引擎 → 重跑"
永远卡在 `book is incomplete`。

决定：`pending_segments()` 取 `status IN ('pending','failed')`；`prepare()` 的重对齐
只重置文本或合成指纹变化的行，因此失败行会被自然捞起。一次运行内的重试次数
仍由 `--max-retries` 限制（默认 3），失败行继续写入 `error` 供 `status` 展示。

**影响**：`test_failed_segment_is_retried_on_next_run` 验证；`--allow-incomplete`
仍封装已完成部分并退出 2，但全书零完成段时直接报错退出 2，不再产生空 M4B。

## ADR-019 Kokoro 语言码由音色推导，音色表随包发布

`KPipeline(lang_code=...)` 必须与音色语言一致，否则中文音色配英文 G2P 会产出错误发音。
`tts/voices.py` 内置 Kokoro-82M 音色表（仅 id/语言/性别元数据，无权重无音频），
`lang_code_for()` 按音色前缀推导，未知音色回退 `z`，`SOUNDBOOK_KOKORO_LANG` 可覆盖。
`epub2m4b voices [--lang z] [--json]` 不下载模型即可列出。

## ADR-020 分章锚点降级（路径 C）：按标题文本回退，理由随章节记录

2026-11-20。ADR-015 第 3 级的落地决定，并修订 B 级。

- **回退位置**：只在 `chaptering._resolve_entry` 的 nav/outline 条目层。`anchors.resolve_anchor` 返回 None 的语义不变（该文档内无法定义此锚点，调用方当作文档首块）。
- **匹配规则**：`_match_heading` 在目标文档的 heading 中先做空白归一化后的精确匹配；其次才做前缀匹配，且两侧都必须不少于 4 字，避免单字标题（如“序”）误对齐。
- **理由取值**：`anchor_text_fallback`（按标题文本找到）和 `anchor_unresolved`（找不到，在文档起点切分）。写入 `Rejection(strategy, reason, {anchor,label,href,match})`。
- **B 级收紧**：`MIN_PREFIX_MATCH_CHARS=4`，较短一侧不足 4 字时只允许相等；`lxml_anchors` 加 `lru_cache(maxsize=32)`，避免对每个条目重复解析整份文档。
- **不吞理由**：`_build_drafts` 的位置去重与空章过滤会把被丢弃候选的理由并入下一个保留章节；`choose_strategy` 把 veto 拒因追加到 `draft.rejected`，不再整体覆盖。
- **呈现**：`anchor_*` 并入 `ChapterPlan.warnings`，不新增顶层字段。`inspect` 文本模式单独打印 warnings 并让 `rejected` 行排除 `anchor_*`，因为降级切分不是策略被否决；`--json` 的 `rejected` 与 `warnings` 都保留 `anchor_*`。`run` 在 prepare 之后向 stderr 输出 `warning: chapter N: anchor_*`。

## ADR-021 发布走 PyPI Trusted Publishing，不再保存 API token

2026-11-20。0.1.0 上传时 TestPyPI token 被误存为 PyPI token，导致 403；同时账号级 token 权限过宽。

- **机制**：`.github/workflows/release.yml` 在 push `v*` tag 时触发。`build` job 只构建一次 `dist/`，校验 tag、`pyproject.toml` 版本与 wheel 内 `soundbook.__version__` 三者一致；`testpypi` 与 `pypi` job 下载同一份 artifact 上传，保证两侧逐字节相同。
- **鉴权**：GitHub OIDC（`permissions: id-token: write` 仅给两个上传 job，工作流顶层为 `contents: read`），仓库与 GitHub secrets 中不存放任何长期凭据。
- **人工闸门**：`pypi` job 依赖 `testpypi`，并使用 GitHub environment `pypi` 的手动批准，作为不可逆上传前的确认。
- **供应链**：`actions/*` 与 `pypa/gh-action-pypi-publish` 均固定到具体 commit SHA，不用浮动 tag。
- **前置（网页配置）**：PyPI 与 TestPyPI 的 `epub2m4b` 项目各添加一个 Trusted Publisher（owner `whoamiWo`、repo `book2sound`、workflow `release.yml`、environment 分别为 `pypi` / `testpypi`），GitHub 仓库创建同名 environment。配置生效后撤销账号级 token 与 TestPyPI token。
- **失败处理**：tag 先于上传创建；若 `build` 或 `testpypi` 失败，修复后发下一个补丁版本，不移动已推送的 tag。若仅 `pypi` job 失败（`testpypi` 已成功），在 GitHub 上只 Re-run failed jobs——整条重跑会因 TestPyPI 拒绝重复文件名而失败。

## ADR-022 辅文判定：非阅读页按关键词全篇跳过，阅读章节仍限首末窗口

2026-11-23。5 本语料的 `chapters_match=否` 全部不是漏切/误切：逐章并列后，预测边界与金标 100% 对齐，差异只在 `classify_skippable` 的辅文判定。`docs/corpus.md` 标注规则明确「版权页、目录页不算」，但旧实现把关键词命中也限制在前 2 章 / 后 1 章窗口内，落在窗口之外的书名页、版权页、目录页（如第 3、4 章）会被当作正文合成。

- **两类关键词分开**：`NON_READING_KEYWORDS`（目录、扉页、版权、书名页、cover、title page、contents、copyright、colophon、书目）全篇命中即跳过，不再受窗口限制；`FRONT_KEYWORDS` / `BACK_KEYWORDS`（前言、序、引言、楔子、后记、附录、致谢、参考文献、番外等）保持标题命中 + 窗口规则；短章仍按既有首末窗口桩长度规则处理。
- **匹配文本**：非阅读页关键词检查「标题 + 第一段」，因为 spine fallback 下章节标题可能退化为文件名（如 `part0001.html`），而「版权页」「目录」只出现在正文第一段；前言/后记等阅读内容关键词仍只检查标题并受首末窗口限制，避免正文首段偶然提到这些词时误跳过。
- **语料复核**：同一 5 本（结构不变，块索引不变）重测 F1 全部 1.000，之前 4 本 `chapters_match=否` 全部消除；百年孤独的编辑导言此前被人工标为 skippable，与规则 1「序算章节」冲突，金标已统一为正文。
- **版本**：这是分章输出语义变化，`PIPELINE_VERSION` 升 `0.2.0`（包版本同步 0.2.0）；块索引未变，旧金标经重生成核对后更新版本头继续可用。除百年孤独编辑导言的一处 skippable 标记更正外，其余边界行保持一致。

## ADR-023 短书分类：非阅读页标记仍生效，首段只认前缀，全跳过有兜底

2026-11-25。ADR-022 把非阅读页判定扩展到全篇后暴露出两个缺陷：`n <= 2` 的提前返回让 1–2 章的书完全不分类，而 `_probe` 把标题与首段拼成一个字符串做无限制子串匹配，正文首段“他翻开目录，检查版权归属……”会被误判成辅文。

- **`n <= 2` 守卫**：保留，但只跳过 stub 与首末窗口规则。原始目的是防止整本短书被 `STUB_CHARS=300` 全部吃掉；非阅读页（目录、版权页、扉页、书名页等）在短书中仍然全篇生效，因为这些页面本来就不该朗读。
- **首段匹配改前缀**：标题仍用 `keyword in title` 子串匹配（标题是元数据）；首段必须 `startswith(keyword)`，先按 `_squash` 去掉全部空白并小写化。正文提到“目录/版权”不再命中，独立的“目录”“版权所有 © …”仍然命中。`Table Of Contents` 这类英文标记以完整短语加入 `NON_READING_KEYWORDS`，而不是回退到无限制子串。
- **`书目` 移出全篇规则**：`书目` 从 `NON_READING_KEYWORDS` 移到 `BACK_KEYWORDS`，中段书目作为可听附录保留，只有落在后置窗口内才跳过。`参考文献` 同样保持窗口规则。
- **全跳过保护**：分类结束后若 `all(d.skippable)`，清空所有 `skippable`。skippable 章节不生成分段（`pipeline.py` 的 `if include_skippable or not draft.skippable`），整本被跳过会让 `run` 以“nothing was synthesized; there is no audio to package”退出码 2；宁可多合成一章，也不产出空结果。该事件不新增 warnings 通道（`classify_skippable` 先于 `ChapterPlan.warnings` 构建，改动签名超出本轮最小修复），只在 docstring 与本 ADR 固定。
- **语料与版本**：5 本复测 F1 仍全部 `1.000`；`3b10558e` 的“已出书目”由 skippable 改为正文，金标相应去掉 `[skippable]`（标注口径随规则更新，不是回退代码）。这是分章选择语义变化，`PIPELINE_VERSION` 升 `0.3.0`（包版本同步）；块索引未变，金标版本头统一更新到 `0.3.0`。

## ADR-024 运行鲁棒性：锁前置、孤儿段清理、惰性模型加载与中断即取消

2026-11-28。审计发现四处与既有决定相悖的实现缺陷，一并固定处理方式。

- **锁前置**：`run` 原本在 `prepare()` 之后才取书级锁，两个并发进程会同时重写 `chapters`/`segments`。
  现在先用 `book_id_from_path`（与 `prepare` 同源的 sha256）算 book_id，取锁成功后再写库；
  锁被占时以退出码 1 报“another epub2m4b process is already working on this book”，不再走
  `main()` 的兜底“unexpected error”。
- **孤儿段清理**：章节数减少（策略切换/合并/去重）后，旧 `segments` 行无任何 chapter 归属，
  会被 `pending_segments` 反复捞起重做。`replace_chapters` 末尾删除
  `chapter_idx NOT IN (SELECT ... FROM chapters)` 的段行；段 FLAC 仍在内容寻址缓存里，
  文本再现时零合成复用（ADR-013 语义不变）。
- **标题只砍“切点所在块”**：`_build_drafts` 原先丢弃跨度内遇到的第一个 heading，fragment
  锚点落在正文段落时会把随后的 `<h2>` 当章节标题静默吞掉。现改为仅当切点块本身是
  heading 才跳过。这改变 fragment 切分书目的章节正文，属分章输出语义变化：
  `PIPELINE_VERSION` 升 `0.3.1`（包版本同步）；边界（`start_key`）不变，本地金标只更新版本头。
- **Kokoro 惰性加载**：`run` 为读 `EngineInfo` 构造的探针实例原先就把 KPipeline 加载进内存，
  合成 worker 又各自加载一份，jobs=1 时整本书运行期间内存里存在两份模型。
  改为构造与 `info()` 均不建 pipeline（`info()` 只 import kokoro 取版本，保持 exit 4 语义），
  首次 `synth` 才加载。
- **中断即取消**：`ThreadPoolExecutor` 上下文退出会等待全部已提交任务，Ctrl-C 形同虚设。
  捕获 `BaseException` 后 `cancel()` 未开始任务并 `shutdown(wait=False, cancel_futures=True)`；
  最多 `jobs` 个进行中的段按 Python 线程语义跑完当前合成，队列不再继续。
- **成品自校验**：`assemble_m4b` 写完 M4B 后即跑 `verify_output`（ffprobe，150 ms 容差），
  偏差进入 `AssembleResult.warnings` 由 CLI 打印，而不是只在测试里校验（接受表 §5 的运行期落地）。
  非 JPEG/PNG 封面（webp/gif/bmp）转码为 MJPEG 再作 attached_pic，避免 mp4 muxer 直接失败。

## ADR-025 打包工作区按书隔离；采样率、磁盘预检与路径规范化

2026-11-28。0.3.1 审计的后续发现：打包阶段的临时文件仍写在全局 `work/` 下，是与“书级锁”自相矛盾的遗漏。

- **按书隔离**：`pipeline.build_artifact` 现在把 `write_cover` 与 `assemble_m4b` 的工作目录设为
  `work/<book_id>/`。书级锁只保证同一本书不被并发处理，不同书可同时运行；`concat.txt`、
  `chapters.ffmeta`、`cover.<ext>` 都是固定名，共享目录下两个进程会互相覆盖，导致封装的
  章节列表/元数据/封面来自另一本书。静音 FLAC 也随之按书存放（每本只有 2–3 个小文件，
  复用收益低于隔离价值）。旧的 `work/concat.txt` 等残留文件不再被读取或写入。
- **采样率来源唯一**：`loudnorm_filter` 的 `aresample` 默认取 `AudioPolicy.sample_rate`，
  不再硬编码 24000。默认值当前仍为 24000，因此输出不变；但 `-ar` 与滤镜不会再出现
  “先降到 24k、再升到策略采样率”的双重重采样。
- **路径规范化**：`run` 在写 artifacts 表前对输出路径做 `expanduser().resolve()`，新鲜度比较
  两侧都是绝对路径。相对 `-o` 在不同 cwd 下重跑不再无谓重打包，`status` 展示的
  `output_path` 也不再依赖当时的 cwd。
- **错误信息**：`status <path>` 读不到文件（不存在/权限）时以退出码 1 报 `cannot read …`，
  不再落进 `main()` 的兜底 “unexpected error”。
- **磁盘预检按文件系统分开并覆盖封装阶段**：`synthesize` 只对缓存挂载检查 FLAC 估算
  （`chars_pending × 5800 × 1.3`）；`build_artifact` 对**输出目录**检查 AAC 估算
  （`已完成字数 × 1778 × 1.3`）。原先两处都对着 cache 挂载检查，且全缓存命中的重跑
  会跳过 `synthesize` 预检，输出盘写满时死在 ffmpeg 里、退出码是 1 而不是约定的 5。
  `doctor` 的 < 512 MB 报告随之降级为 WARN（`doctor` 打印、不退出；`run` 继续），
  避免小书被粗略阈值一票否决——精确预检仍是权威。
- **时间轴永远按段采样率计**：段 FLAC 固定 24 kHz（`util.audio.SAMPLE_RATE`），
  `build_timeline` 与静音文件必须用该采样率；`AudioPolicy.sample_rate` 只用于成品
  `-ar` 与 loudnorm `aresample`。原先把策略采样率传进时间轴：≠24000 时毫秒全错，
  且静音文件与段文件采样率混用会让 concat 失败。`Timeline.sample_rate` 语义
  （“它所计数的采样的采样率”）不变。
- **版本**：不改解析/清洗/分章/分段语义，`PIPELINE_VERSION` 保持 `0.3.1`；包版本升 `0.3.2`。
  回归测试：`test_work_files_are_per_book`、`test_relative_output_rerun_from_another_cwd_is_up_to_date`、
  `test_status_on_missing_file_exits_1_with_a_message`、`test_filter_resamples_to_the_policy_sample_rate`、
  `test_doctor_low_space_is_advisory`、`test_small_book_runs_with_modest_free_space`、
  `test_packaging_space_check_uses_the_output_filesystem`、
  `test_non_default_output_sample_rate_keeps_the_timeline_accurate`。

## ADR-026 输出文件防覆盖、缓存与临时目录回收、schema 版本化

2026-11-29。0.3.2 发布后的债务清理（A 档）。四项决定，均不触及分章/清洗/分段语义。

- **输出防覆盖**：`run` 在封装前查询 `artifacts` 表，若目标绝对路径已属于**另一本书**
  （`book_id` 不同）则退出码 1 并提示 `--overwrite`。判定时允许一个例外：旧 artifact 所属
  书籍的 `books.path` 与当前输入 resolve 后相同——这是“同一 EPUB 编辑后重跑”的正常流程，
  `book_id` 会变但必须允许覆盖。同时按输出路径加 `locks/out-<sha256(path)[:32]>.lock` 非阻塞锁，
  两个进程写同一目标时第二个快速失败，而不是靠最后 rename 胜出。
- **GC**：`work/<book_id>/` 在封装成功后 `rmtree`（失败时保留供排查，内容只是 concat 列表、
  ffmeta、封面与 2–3 个小静音 FLAC）；`run` 启动时清理 0.3.2 之前遗留在共享 `work/` 根目录的
  固定名文件。缓存侧新增 `cache size / verify [--prune] / prune [--older-than --unused --dry-run]`。
  `--unused` 只能看到当前 `SOUNDBOOK_HOME` 的数据库引用，因此帮助文本与 README 都明确提示
  不要在多库共享缓存时使用；`--older-than` 是唯一安全的跨库清理方式（内容寻址下误删只会
  导致重新合成，不会产出错误音频）。
- **schema 版本化**：`db.SCHEMA_VERSION` + `MIGRATIONS` 阶梯，连接时读 `PRAGMA user_version`；
  版本 0（无标记的旧库）先 `executescript(SCHEMA)`（全部 `IF NOT EXISTS`，对已有库幂等），
  再按阶梯补迁移并写回版本号。基线迁移 `_migrate_v1` 为空，只为把已有数据库“盖章”。
  以后删 `chapters.status` 死列或加约束时，只需新增一条迁移而不必重写 `connect`。
- **单源 24 kHz**：段音频采样率只在 `util/audio.SAMPLE_RATE` 定义，`assemble.silence` 与
  `assemble.concat` 改为导入。ADR-025 已经证明散落的采样率常量会出错，这里消除最后一个隐患。
- **`verify_output` 双端校验**：除 START（150 ms）外校验 END（300 ms，AAC 尾部编码延迟），
  并对 `end_ms <= start_ms` 的空章节直接报问题；空 span 在 ffmetadata 里是合法的，所以只能
  在自校验里发现。
- **事务拆分与 busy_timeout**：`prepare()` 写完章节行即 commit，再进入清洗/分段；`connect()`
  设 `busy_timeout=60000`。原实现把整段 CPU 工作包在一个隐式写事务里，另一本书的进程要等它结束。
  分段重建是幂等的，中途崩溃由下次运行修复。
- **版本**：`PIPELINE_VERSION` 保持 `0.3.1`（无语义变化），包版本升 `0.3.3`。
  回归测试：`test_output_owned_by_another_book_requires_overwrite`、
  `test_run_blocks_while_another_process_writes_the_output`、
  `test_legacy_shared_work_files_are_removed_on_run`、`test_work_files_are_per_book`（改为断言
  work 目录被回收）、`tests/e2e/test_cache.py`（size/verify/prune/dry-run）、
  `test_connect_stamps_the_schema_version`、`test_schema_version_survives_reconnect`。

## ADR-027 EPUB 元数据进入 M4B，纳入 artifact 指纹

2026-11-29。0.4.0 的功能项：成品 M4B 原先只写 `title`/`artist="epub2m4b"`/`album`/`language`，
播放器里作者信息缺失。

- **提取**：`loader` 从 `epubx.Metadata` 读取 `creators`、`publisher`、`date`、`description`，
  写入 `BookInfo.author/publisher/date/description`。作者行 `role='aut'` 优先，
  没有 aut 时退化为全部 contributor（Calibre/Epubor 会塞入 `Epubor`、`eCore` 之类的
  贡献者条目，但至少有名字总比空好）；`date` 截取前 10 位为 `YYYY-MM-DD`，无法解析则为 `None`。
- **写入**：`build_ffmeta` 新增 `album/date/publisher/genre/comment`；`artist` 默认值从
  `"epub2m4b"` 变为 `author or "epub2m4b"`。`build_ffmpeg_argv` 追加 audiobook 提示标签
  `track=1/1`、`disc=1/1`、`compilation=1`，不改变音频参数。
- **指纹**：新增 `m4b.metadata_digest()`（title/author/publisher/date/description/language 的
  sha256）并入 `artifact_fingerprint`，同时把 `aac_profile` 也纳入（之前只在 CLI 的 build_opts
  里比较，指纹本身缺这一项）。元数据变化会触发重新封装，但不重新合成——音频 key 不受影响。
- **兼容**：旧 artifact 的 `build_opts` 没有 `metadata_digest`，首次 `run` 会重建一次。
- **已知限制**：ffmpeg 的 `ipod` muxer 不写 `publisher`（MP4 无对应 atom），该字段只保留在
  ffmetadata 输入中；`comment` 仅在书有 `dc:description` 时出现。
- **版本**：`PIPELINE_VERSION` 不变（分段与缓存键不受影响），包版本升 `0.4.0`。
  回归测试：`test_metadata_fields_are_loaded_from_epub`、`test_ffmeta_includes_book_metadata_and_escapes_values`、
  `test_audiobook_tags_are_written`、`test_status_json`、`test_inspect_json`（新增 `text_fingerprint` 断言）。

## ADR-027 审计修复：全局合成锁、取消语义与产物新鲜度按文件大小校验

2026-12-05。0.4.0 的运行时审计（真实并发复现）发现三类问题：状态回退、缓存被并发清理、
产物被截断仍判为"最新"。

- **全局合成锁**：`cache prune` / `cache verify --prune` 依据"数据库未引用"删除 FLAC，而
  worker 写完 FLAC 到主线程 `mark_done` 之间存在窗口，剪枝会删掉正在使用的文件。现在
  `run` 在书级锁之后、写库之前非阻塞获取 `locks/synthesis.lock` 并持有到封装结束；剪枝与
  `--prune` 校验同样需要该锁，拿不到就以退出码 1 报错。**这取代了 ADR-025 的"不同书可同时
  运行"**：不同书现在串行，代价换来"删除中的文件一定不在使用中"的强保证。只读查询
  （`status`/`inspect`/`cache size`/`--dry-run`）不受影响，`inspect` 改为与 `run` 共享书级锁。
- **取消语义**：`synthesize` 原先 `shutdown(wait=False)` 后直接返回，CLI 随即释放书级锁，
  旧 worker 仍在写缓存，第二个进程进来会与之并发。现在用 `threading.Event` 作为取消标记，
  异常路径 `shutdown(wait=True, cancel_futures=True)`，等运行中的 worker 结束后再抛出。
  已在运行的 TTS 请求无法被 Python 中断，因此中断的代价是"等当前段跑完"。
- **产物新鲜度**：`build_opts` 记录 `output_size`，`_artifact_is_fresh` 除指纹外还比较磁盘上
  文件大小；截断/被外部改写的 M4B 不再被判为最新。旧 artifact 无 `output_size`，首次 `run`
  重新封装一次。
- **输出保护**：`-o` 指向输入 EPUB（含软链接）直接拒绝；输出路径上已存在但数据库无 artifact
  记录的文件（例如用户自己的 `notes.txt`）必须显式 `--overwrite`。
- **其他**：`--rate` 要求有限正数；远程 TTS 响应限制 64 MiB；`SOUNDBOOK_TTS_API_KEY` /
  `OPENAI_API_KEY` 以 `Authorization: Bearer` 发送；ffmpeg 子进程默认 3600 s 超时
  （`SOUNDBOOK_FFMPEG_TIMEOUT`）；不可读输入统一退出码 3；FLAC 落盘 fsync 后才入库。
  回归测试：`test_run_never_overwrites_input_epub`、`test_unowned_existing_output_requires_overwrite`、
  `test_interruption_waits_for_running_workers`、`test_cache_deletion_is_blocked_during_synthesis`、
  `test_truncated_output_is_rebuilt`、`test_measure_treats_a_timeout_as_unusable`、
  `test_cache_prune_rejects_negative_older_than`。
