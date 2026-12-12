---
doc_id: SOP-11
title: 《证书过期》处理 SOP
version: 1.0
updated: 2026-12-15
fault_types: cert_expired
auto_fix_allowed: yes
related_scenarios: S05
---

# SOP-11 《证书过期》处理 SOP

## 适用症状

- 适用节点：prod-app-01（SaaS 平台 saas-api 的 HTTPS 证书）、hq-app-01（OA 协同 oa-web 的 HTTPS 证书）。屿杉科技模拟环境，数据均为虚构，仅做演示用途。
- 证书表现：`cert show` 返回 `days_left` 小于等于 0。
- 客户端表现：TLS 握手失败，日志出现 `certificate has expired`。
- 预警：`days_left` 为 1 至 14 时只记录预警，不处置，本篇不触发。

## 排查步骤

1. 确认证书已过期。执行 `nodectl --node prod-app-01 cert show --service saas-api`。记录 `not_after` 与 `days_left`。`days_left` 小于等于 0 才进入处置。
2. 核对服务实际加载的证书。执行 `nodectl --node prod-app-01 cert show --service saas-api --loaded`。若磁盘上的证书指纹与已加载的指纹不一致，磁盘上的证书是有效的，只需重载，转第 6 步判定。
3. 查找可用的替换证书。执行 `nodectl --node prod-app-01 cert store list --subject saas-api.internal`。存在 `not_after` 晚于当前时间 90 天以上且 `status=valid` 的条目，才视为有可用替换证书。
4. 验证替换证书。执行 `nodectl --node prod-app-01 cert verify --store-id <store_id>`。证书链完整、私钥与证书匹配，返回 `ok`。
5. 查错误原文。执行 `nodectl --node prod-app-01 logs query --keyword "certificate has expired" --window 1h`。有命中才能与过期对上。
6. 根因判定。第 1 步 `days_left<=0`、第 5 步有命中、第 3 步与第 4 步通过，判定为证书过期且有可用替换。第 2 步指纹不一致时，改为仅执行重载。第 3 步无可用替换证书，不自行申请或签发证书，转 SOP-14。

## 处置命令

| 步骤 | 命令 | 预期效果 |
|---|---|---|
| 0 | `nodectl --node prod-app-01 cert snapshot --service saas-api` | 记录当前证书与私钥的文件路径和指纹，返回 snapshot_id（SNAP_CERT），旧文件保留 |
| 1 | `nodectl --node prod-app-01 cert install --service saas-api --from-store <store_id>` | 替换证书写入服务配置目录，`cert show` 读回新的 `not_after` |
| 2 | `nodectl --node prod-app-01 service reload --name saas-api` | saas-api 加载新证书，不中断进程 |
| 3 | `nodectl --node prod-app-01 probe cert_valid --service saas-api --min-days 30` | 有效期不少于 30 天，验收通过 |
| 4 | `nodectl --node prod-app-01 probe http --path /health --service saas-api --timeout 5s` | 返回 HTTP 200，验收通过 |

仅在第 2 步判定为指纹不一致时，只执行步骤 2 与步骤 4，跳过步骤 1。

## 风险提示

- 旧证书与私钥文件只允许替换路径，不删除。删除后无法回滚。
- 替换证书不得来自未验证的来源。只使用证书库内 `status=valid` 的条目。
- `cert install` 报 `key mismatch` 时立即停止，不做覆盖。
- `service reload` 失败时，不改用 `service restart`，避免在 TLS 握手中断的情况下扩大影响面，先按回滚方法退回。

## 回滚方法

| 回滚顺序 | 对应步骤 | 回滚命令 | 回滚后应恢复到 |
|---|---|---|---|
| 1 | 步骤 1 | `nodectl --node prod-app-01 cert install --service saas-api --from-snapshot SNAP_CERT` | 证书路径恢复为快照记录的旧证书 |
| 2 | 步骤 2 | `nodectl --node prod-app-01 service reload --name saas-api` | saas-api 加载回滚后的证书 |

回滚后证书仍然过期，TLS 握手继续失败，属于预期结果。按 SOP-14 转人工，附上证书库清单、`cert verify` 结果与握手失败日志。SNAP_CERT 快照保留，不回滚。
