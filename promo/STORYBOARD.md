# MOSS 宣传片分镜（3-5 分钟）

> 生成器：`promo/build_video.py`；旁白文本：`promo/narration.py`
> 产物：`promo/build/moss_promo.mp4`（1920×1080@24fps，中文旁白 + 烧录字幕 + 环境垫乐）
> 原则：所有演示画面来自真实 CLI 输出（隔离工作区 + MOSS_ARCHETYPE=pharma + demo 种子）

## 结构（11 段，节奏由旁白实际时长驱动）

| # | 段落 | 画面 | 旁白要点 |
|---|------|------|----------|
| S1 | 冷开场 hook | 黑屏打字机「会议结束了。」→「然后呢？」 | 决策死在散会那一刻 |
| S2 | 问题 | ERP/CRM/OA 时代表 + 三连问 | 四十年企业软件没系统管决策 |
| S3 | 定位 | MOSS logo 揭幕 + 一句话定位 | 把决策变成第一管理对象 |
| S4 | 铁律 | 双栏字卡 Agent vs Reasoner | LLM 只做提取，推理机做裁判 |
| S5 | 实录 A | 终端打字：`moss compile`（ERROR 不可跳过） | 治理完备性零人工打标签 |
| S6 | 实录 B | 终端打字：`moss hermit` 23 分类，role_* 高亮 | 分类全部由 OWL 推理产出 |
| S7 | 组织本体 | `moss org show pharma` + 4 原型卡片 + 环境变量 | 通用层恒定，换公司换一个变量 |
| S8 | 架构 | 分层架构图逐层点亮 | 零侵入接入；双向治理 |
| S9 | 降级 | 双迷你终端「无 Java→fallback」「无 LLM→照常」 | 同一本体派生，绝不漂移 |
| S10 | 升华 | 引言字卡 | 组织第一次拥有决策记忆 |
| S11 | 收尾 | logo + 仓库地址 + MIT/CC | CTA |

## 产出物

- `promo/build/moss_promo.mp4` — 成片（不入库，本地交付）
- `promo/build/audio/seg_*.wav` — 旁白分段（macOS `say` Tingting 声）
- `promo/build/frames/` — 逐帧 PNG（渲染后可删）
