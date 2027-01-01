# 抽取度量基线 · 2027-01-01 · deepseek-flash

- 语料：`tests/corpus`（30 份）
- 链路：AgentExtractor（真实 LLM；无 langchain 时降级 Extractor）
- 对齐：`_title_match_score ≥ 0.7`（与引擎去重阈值一致）

## 总览

| 指标 | P | R | F1 |
|---|---|---|---|
| decisions.title | 0.81 | 0.86 | 0.84 |
| decisions.owner | 0.56 | 0.59 | 0.57 |
| decisions.deadline | 0.81 | 0.86 | 0.84 |
| decisions.owner_role | 0.60 | 0.65 | 0.63 |
| decisions.domain | 0.31 | 0.33 | 0.32 |
| issues（标题级） | 0.71 | 0.69 | 0.70 |
| updates（标题级） | 0.00 | 0.00 | 0.00 |

## 分场景

| 场景 | 文档 | 决策匹配 | title F1 | owner P | deadline P | 域 P |
|---|---|---|---|---|---|---|
| email | general/email/001.txt | 1/1 | 1.00 | 1.00 | 1.00 | 1.00 |
| email | general/email/002.txt | 1/1 | 1.00 | 0.00 | 1.00 | 1.00 |
| email | general/email/003.txt | 1/2 | 0.50 | 0.00 | 0.50 | 0.50 |
| email | general/email/004.txt | 1/1 | 0.67 | 0.50 | 0.50 | 0.50 |
| email | general/email/005.txt | 1/1 | 1.00 | 1.00 | 1.00 | 1.00 |
| meeting | general/meeting/001.txt | 1/3 | 0.33 | 0.33 | 0.33 | 0.33 |
| meeting | general/meeting/002.txt | 2/3 | 0.67 | 0.67 | 0.67 | 0.33 |
| meeting | general/meeting/003.txt | 2/3 | 0.67 | 0.00 | 0.67 | 0.33 |
| meeting | general/meeting/004.txt | 3/3 | 1.00 | 0.00 | 1.00 | 0.33 |
| meeting | general/meeting/005.txt | 3/3 | 1.00 | 1.00 | 1.00 | 1.00 |
| project | general/project/001.txt | 2/2 | 0.80 | 0.67 | 0.67 | 0.00 |
| project | general/project/002.txt | 1/2 | 0.29 | 0.20 | 0.20 | 0.00 |
| project | general/project/003.txt | 2/2 | 1.00 | 1.00 | 1.00 | 0.00 |
| project | general/project/004.txt | 0/2 | 0.00 | — | — | — |
| project | general/project/005.txt | 1/2 | 0.40 | 0.33 | 0.33 | 0.00 |
| weekly | general/weekly/001.txt | 2/2 | 1.00 | 1.00 | 1.00 | 1.00 |
| weekly | general/weekly/002.txt | 2/2 | 1.00 | 1.00 | 1.00 | 0.00 |
| weekly | general/weekly/003.txt | 2/2 | 1.00 | 1.00 | 1.00 | 0.00 |
| weekly | general/weekly/004.txt | 2/2 | 1.00 | 1.00 | 1.00 | 0.00 |
| weekly | general/weekly/005.txt | 2/2 | 1.00 | 1.00 | 1.00 | 1.00 |
| meeting | pharma/meeting/001.txt | 3/3 | 1.00 | 1.00 | 1.00 | 0.67 |
| meeting | pharma/meeting/002.txt | 3/3 | 1.00 | 0.67 | 1.00 | 0.67 |
| meeting | pharma/meeting/003.txt | 3/3 | 1.00 | 1.00 | 1.00 | 0.00 |
| meeting | pharma/meeting/004.txt | 3/3 | 1.00 | 1.00 | 1.00 | 0.00 |
| meeting | pharma/meeting/005.txt | 3/3 | 1.00 | 0.00 | 1.00 | 0.00 |
| weekly | pharma/weekly/001.txt | 2/2 | 1.00 | 1.00 | 1.00 | 1.00 |
| weekly | pharma/weekly/002.txt | 2/2 | 1.00 | 0.00 | 1.00 | 0.00 |
| weekly | pharma/weekly/003.txt | 2/2 | 1.00 | 0.00 | 1.00 | 0.00 |
| weekly | pharma/weekly/004.txt | 2/2 | 1.00 | 0.00 | 1.00 | 0.00 |
| weekly | pharma/weekly/005.txt | 2/2 | 1.00 | 0.50 | 1.00 | 0.00 |

## 错误样本（归因：提示 / 词汇表 / 分块）

### general/email/003.txt
- 漏抽：客户A沟通口径准备
- 多抽：客户沟通口径
- 改写带（同一决策换了说法，低于 0.7 对齐阈值；引擎会记成重复决策）：「客户A沟通口径准备」↔「客户沟通口径」(0.67)

### general/email/004.txt
- 多抽：Q4新品发布会执行

### general/meeting/001.txt
- 漏抽：四季度差旅预算统一削减15%；供应商账期由60天延长至90天
- 多抽：四季度差旅预算削减；供应商账期调整
- 改写带（同一决策换了说法，低于 0.7 对齐阈值；引擎会记成重复决策）：「四季度差旅预算统一削减15%」↔「四季度差旅预算削减」(0.64)

### general/meeting/002.txt
- 漏抽：安全培训学时不达标班组暂停上岗并补训
- 多抽：班组安全培训补训
- 改写带（同一决策换了说法，低于 0.7 对齐阈值；引擎会记成重复决策）：「安全培训学时不达标班组暂停上岗并补训」↔「班组安全培训补训」(0.41)

### general/meeting/003.txt
- 漏抽：冻结新功能开发两周集中修复稳定性
- 多抽：新功能开发冻结与线上稳定性问题修复
- 改写带（同一决策换了说法，低于 0.7 对齐阈值；引擎会记成重复决策）：「冻结新功能开发两周集中修复稳定性」↔「新功能开发冻结与线上稳定性问题修复」(0.57)

### general/project/001.txt
- 多抽：生产系统迁移至新平台

### general/project/002.txt
- 漏抽：室外管网主干管铺设
- 多抽：新园区一期主体结构封顶；新园区一期机电安装；室外管网施工统筹；新园区项目关键路径（机电安装—联合调试—竣工验收）

### general/project/004.txt
- 漏抽：BOM替代料认证测试；物流方案承运商招标

### general/project/005.txt
- 漏抽：知识平台全文检索功能上线
- 多抽：全文检索功能开发；平台正式上线
- 改写带（同一决策换了说法，低于 0.7 对齐阈值；引擎会记成重复决策）：「知识平台全文检索功能上线」↔「全文检索功能开发」(0.43)

