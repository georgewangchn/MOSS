# 抽取度量基线 · 2027-01-01 · deepseek-flash

- 语料：`tests/corpus`（30 份）
- 链路：AgentExtractor（真实 LLM；无 langchain 时降级 Extractor）
- 对齐：`_title_match_score ≥ 0.7`（与引擎去重阈值一致）

## 总览

| 指标 | P | R | F1 |
|---|---|---|---|
| decisions.title | 0.68 | 0.64 | 0.66 |
| decisions.owner | 0.35 | 0.33 | 0.34 |
| decisions.deadline | 0.67 | 0.63 | 0.65 |
| decisions.owner_role | 0.45 | 0.42 | 0.43 |
| decisions.domain | 0.26 | 0.24 | 0.25 |
| issues（标题级） | 0.48 | 0.41 | 0.44 |
| updates（标题级） | 0.00 | 0.00 | 0.00 |

## 分场景

| 场景 | 文档 | 决策匹配 | title F1 | owner P | deadline P | 域 P |
|---|---|---|---|---|---|---|
| email | general/email/001.txt | 1/1 | 1.00 | 1.00 | 1.00 | 1.00 |
| email | general/email/002.txt | 0/1 | 0.00 | 0.00 | 0.00 | 0.00 |
| email | general/email/003.txt | 1/2 | 0.50 | 0.00 | 0.00 | 0.00 |
| email | general/email/004.txt | 1/1 | 1.00 | 1.00 | 1.00 | 1.00 |
| email | general/email/005.txt | 1/1 | 1.00 | 0.00 | 1.00 | 1.00 |
| meeting | general/meeting/001.txt | 3/3 | 1.00 | 1.00 | 1.00 | 1.00 |
| meeting | general/meeting/002.txt | 2/3 | 0.67 | 0.00 | 0.67 | 0.67 |
| meeting | general/meeting/003.txt | 3/3 | 1.00 | 0.00 | 1.00 | 0.33 |
| meeting | general/meeting/004.txt | 3/3 | 1.00 | 0.00 | 1.00 | 0.33 |
| meeting | general/meeting/005.txt | 2/3 | 0.67 | 0.67 | 0.67 | 0.67 |
| project | general/project/001.txt | 0/2 | 0.00 | — | — | — |
| project | general/project/002.txt | 1/2 | 0.29 | 0.20 | 0.20 | 0.00 |
| project | general/project/003.txt | 2/2 | 1.00 | 1.00 | 1.00 | 0.00 |
| project | general/project/004.txt | 1/2 | 0.33 | 0.25 | 0.25 | 0.00 |
| project | general/project/005.txt | 0/2 | 0.00 | — | — | — |
| weekly | general/weekly/001.txt | 1/2 | 0.50 | 0.50 | 0.50 | 0.50 |
| weekly | general/weekly/002.txt | 2/2 | 1.00 | 1.00 | 1.00 | 0.50 |
| weekly | general/weekly/003.txt | 2/2 | 1.00 | 1.00 | 1.00 | 0.00 |
| weekly | general/weekly/004.txt | 2/2 | 1.00 | 1.00 | 1.00 | 0.00 |
| weekly | general/weekly/005.txt | 1/2 | 0.50 | 0.50 | 0.50 | 0.00 |
| meeting | pharma/meeting/001.txt | 2/3 | 0.67 | 0.00 | 0.67 | 0.00 |
| meeting | pharma/meeting/002.txt | 3/3 | 1.00 | 0.00 | 1.00 | 0.67 |
| meeting | pharma/meeting/003.txt | 3/3 | 1.00 | 1.00 | 1.00 | 0.00 |
| meeting | pharma/meeting/004.txt | 3/3 | 1.00 | 0.00 | 1.00 | 0.00 |
| meeting | pharma/meeting/005.txt | 0/3 | 0.00 | — | — | — |
| weekly | pharma/weekly/001.txt | 0/2 | 0.00 | 0.00 | 0.00 | 0.00 |
| weekly | pharma/weekly/002.txt | 1/2 | 0.50 | 0.00 | 0.50 | 0.00 |
| weekly | pharma/weekly/003.txt | 0/2 | 0.00 | — | — | — |
| weekly | pharma/weekly/004.txt | 0/2 | 0.00 | 0.00 | 0.00 | 0.00 |
| weekly | pharma/weekly/005.txt | 1/2 | 0.50 | 0.00 | 0.50 | 0.00 |

## 错误样本（归因：提示 / 词汇表 / 分块）

### general/email/002.txt
- 漏抽：组织ERP数据迁移方案架构评审
- 多抽：组织ERP架构评审会议，确认数据迁移方案技术路线

### general/email/003.txt
- 漏抽：客户A包装破损投诉根因分析与纠正措施报告
- 多抽：提交客户A批次20261108包装破损根因分析与纠正措施报告

### general/meeting/002.txt
- 漏抽：全厂设备安全隐患排查整改
- 多抽：开展全厂设备安全隐患排查并完成整改闭环

### general/meeting/005.txt
- 漏抽：来料检验比例提升至30%
- 多抽：将供应商来料检验比例从10%提升至30%

### general/project/001.txt
- 漏抽：数据迁移脚本开发与单元测试；双轨验证方案设计

### general/project/002.txt
- 漏抽：室外管网主干管铺设
- 多抽：新园区一期主体结构封顶（进度85%）；新园区一期机电安装（进度30%）；室外管网施工统筹；按关键路径管控：机电安装 → 联合调试 → 竣工验收

### general/project/004.txt
- 漏抽：物流方案承运商招标
- 多抽：年度降本8%目标；物流方案优化；替代料认证至全面切换关键路径

### general/project/005.txt
- 漏抽：首批知识库内容结构化导入；知识平台全文检索功能上线

### general/weekly/001.txt
- 漏抽：移动端推送服务重构方案评审
- 多抽：启动移动端推送服务重构

### general/weekly/005.txt
- 漏抽：精益生产试点线扩展方案
- 多抽：推进精益生产试点线扩展

### pharma/meeting/001.txt
- 漏抽：年度GMP自检自查报告
- 多抽：开展年度GMP自检

### pharma/meeting/005.txt
- 漏抽：数据可靠性（ALCOA）专项整改；审计文档自查报告；委托外部机构GMP模拟审计

### pharma/weekly/001.txt
- 漏抽：IND申报资料药理毒理部分初稿；动物实验方案设计评审
- 多抽：启动IND申报资料撰写；推进动物实验方案设计

### pharma/weekly/002.txt
- 漏抽：工艺验证三批生产及验证报告
- 多抽：完成工艺验证三批生产

### pharma/weekly/003.txt
- 漏抽：重点供应商现场审计报告；留样稳定性考察计划更新

### pharma/weekly/004.txt
- 漏抽：产品年度报告初稿；标签说明书更新合规审核
- 多抽：启动产品年度报告撰写；推进标签说明书更新

### pharma/weekly/005.txt
- 漏抽：个例报告随访质量提升专项抽查复核方案
- 多抽：推进个例报告随访质量提升专项

