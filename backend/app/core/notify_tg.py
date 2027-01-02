"""Telegram staff notifications (review-v5.2 §10).

Best effort, off the request path: callers use :func:`spawn` (a tracked asyncio task) and
:func:`notify` never raises. The bot token is the ``telegram_bot_token`` tenant secret; it is
read only here, sent only to api.telegram.org and never logged (failures log the exception
class, not the message, because httpx messages can carry the URL). Messages carry an event
label, order no, product title, amount and an admin link: never card secrets or buyer
contact data. Dedupe/throttle keys are set only once a message is actually going out.

Language: the tenant setting ``notifications.telegram_language`` (``en`` by default, ``zh-CN``
selectable in the console). Callers never write prose: they pass :class:`T` keys from
``TEXTS`` (rendered when the message goes out, in the tenant's language) and plain strings only
for data (titles, order numbers, amounts).
"""

from __future__ import annotations

import asyncio
import html
import logging
import uuid
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.core import secretbox
from app.core.db import tenant_session
from app.core.money import fmt
from app.core.resources import Resources
from app.core.settings_v5 import section
from app.modules.content.site import tenant_settings

log = logging.getLogger("app.notify_tg")

EVENTS = (
    "order_paid",
    "chat_message",
    "after_sales",
    "payment_review",
    "reseller_application",
    "low_stock",
    "direct_verify",
    "gateway_down",
    "large_payment",
    "supplier",
)
API = "https://api.telegram.org/bot{token}/sendMessage"
TIMEOUT_S = 5.0
LOW_STOCK_BELOW = 3
LABELS = {
    "order_paid": "Order paid",
    "chat_message": "New buyer message",
    "after_sales": "After-sales request",
    "payment_review": "Payment needs review",
    "reseller_application": "Reseller application",
    "low_stock": "Low card stock",
    "direct_verify": "Stripe verification needed",
    "gateway_down": "Payment gateway problem",
    "large_payment": "Large payment",
    "supplier": "Supplier needs attention",
}
DEFAULT_LANG = "en"
# every staff-facing sentence, per language; ``en`` is the source and must hold every key
TEXTS: dict[str, dict[str, str]] = {
    "en": {
        **{f"label.{k}": v for k, v in LABELS.items()},
        "label.urgent_manual_paid": "URGENT: manual order paid",
        "label.urgent_reminder": "URGENT: buyer reminder",
        "label.urgent_direct_verify": "URGENT: Stripe verification needed",
        "label.urgent_no_gateway": "URGENT: no payment gateway available",
        "label.urgent_disk_low": "URGENT: server disk almost full",
        "label.urgent_login_attack": "URGENT: sign-in attack",
        "label.urgent_backup": "URGENT: no recent backup",
        "label.urgent_offsite": "URGENT: no recent off-site backup copy",
        "label.urgent_restarts": "URGENT: a service keeps crashing",
        "label.urgent_service_down": "URGENT: a service is down",
        "label.ops_blind": "Server monitoring is not reporting",
        "label.checkout_stuck": "A buyer is stuck at the account check",
        "label.checkout_broken": "A product cannot be ordered",
        "label.security": "Security",
        "label.supplier_switch": "Backup supplier used",
        "label.supplier_balance": "Top up a supplier",
        "label.card_range": "Card range refused",
        "label.supplier_recovered": "Supplier works again",
        "label.test": "Test",
        "test.body": "Test message from your store settings.",
        "order.no": "Order {no}",
        "order.manual_ship_now": "manual delivery: ship now",
        "order.manual": "manual delivery",
        "order.auto": "auto delivery",
        "order.staff": "staff order by {by}, {amount} received outside the shop",
        "order.second_payment": "SECOND payment, refund it: trade {trade}",
        "order.expedite": "Buyer asks to ship this manual order now",
        "stock.after_order": "Available after this order: {n}",
        "aftersales.reason": "Reason: {reason}",
        "chat.from": "From {who}",
        "chat.type": "Type: {type}",
        "reseller.store": "Store: {slug}",
        "reseller.applicant": "Applicant: {who}",
        "job.dead": "Delivery job {topic} #{id} failed {n} times and was dropped",
        "job.maybe_undelivered": "Order {order} may be undelivered",
        "pay.stale": "Payment attempt for {no} has been unresolved for 24 h",
        "pay.check_gateway": "Check the gateway console",
        "proc.job_stuck": "Procurement job {job} is {state} ({code})",
        "proc.order_waits": "Order {order} waits for a supplier code",
        "proc.void_failed": "Job {job}: the supplier code/card of order {order} could not be "
        "voided and may still be live. Delete it at the supplier or retry the void",
        "proc.direct_done": "Job {job}: order {order} was refunded or closed after the supplier "
        "completed the subscription on the buyer's account. It cannot be undone through the "
        "API: decide how to recover it with the supplier",
        "proc.sessions_overdue": "{n} sealed buyer session(s) outlived their maximum age: the "
        "procurement is not cleaning up. Direct-order checkout is paused; check procurement",
        "proc.offer_off": "Direct source ...{offer} was switched OFF after repeated declined "
        "orders (check the funding card); re-enable it in the console when fixed",
        "proc.cost_over": "Direct job ...{offer}: a completed order cost MORE than its budget; "
        "check the supplier's price and the offer's cost estimate",
        "proc.switched": "{frm} did not deliver. {to} has the order now, nothing was charged",
        "proc.switch_why": "Reason: {reason} ({code})",
        "proc.last_supplier": "Last supplier asked: {supplier}",
        "proc.switch_todo": "What to do: {todo}",
        "proc.sms_backup": "{frm} sold no number for country {country}. {to} did",
        "proc.issuer_backup": "{frm} opened no card for a ZZSHU order. {to} did",
        "proc.range_refused": "{product} refused a card of the range {bin} (ends in {last4}), "
        "nothing was charged ({code})",
        "proc.range_next": "The order is tried once more at {supplier} with a card of another "
        "range. If that one is accepted, the refused range waits a day",
        "proc.cooldown": "{supplier} failed {n} {product} orders in a row (nothing was charged). "
        "For {hours} h new orders go to the other suppliers first, then it is tried again",
        "proc.recovered": "{supplier} finished a {product} order and is back in its normal place",
        "why.balance": "its balance is too low",
        "why.price": "its price is above your limit",
        "why.amount": "the price or the card amount changed during the order",
        "why.checkout": "the payment page was blocked before the bank was asked",
        "why.sign_in": "it did not accept the buyer's sign-in",
        "why.silent": "it did not answer",
        "why.stock": "it does not offer this right now",
        "why.card": "no card could pay",
        "why.two_cards": "it refused two cards of different ranges, so the cards are probably not "
        "the cause",
        "why.range": "its card was refused and it has no other card range to try",
        "why.paused": "it is paused after earlier failures",
        "why.other": "it refused the order",
        "todo.balance": "top up {supplier}",
        "todo.price": "check its price. The limit is under Suppliers, card funding",
        "todo.checkout": "nothing now. The shop does not use this card for this product again",
        "todo.silent": "check its website. If it is down, the backups keep selling",
        "todo.card": "check the cards and the daily limit under Suppliers, card funding",
        "todo.two_cards": "nothing now. If the next supplier fails too, ask the buyer to check the "
        "account (country, unpaid plan) or to use another one",
        "todo.range": "look at the card ranges under Suppliers, card funding, and add another one",
        "todo.other": "if this message comes again, pass it on to your developer",
        "proc.wallet_short": "Not enough for: {plans}",
        "proc.zzshu_card": "zzshu job ...{offer}: its dedicated card was not swept back to the "
        "wallet (card id in the job timeline); look at it by hand",
        "proc.supplier_paused": "Supplier {code} ({env}) is paused for new orders",
        "proc.pause_reason": "Reason: {reason} ({kind})",
        "proc.wallet_low": "{code} wallet is low: {balance} USD (alert below {limit} USD)",
        "proc.points_low": (
            "card.zzshu.pro points are low: {points} left (alert at {limit}); "
            "each successful order uses one"
        ),
        "proc.points_low_hint": "Buy more points on card.zzshu.pro so new orders keep working",
        "proc.cap_80": "Daily card funding limit 80 % used: {spent} of {cap} USD today",
        "proc.cap_reached": (
            "Daily card funding limit reached ({cap} USD): "
            "new card top-ups wait until 00:00 UTC or a higher limit"
        ),
        "proc.cap_hint": "Raise the daily limit in Procurement funding settings if needed",
        "proc.wallet_low_hint": "Top up the supplier wallet so new cards and top-ups keep working",
        "proc.sms_wallet_hint": "Top up this SMS supplier so buyers keep getting numbers",
        "verify.vendor_order": "ZovoCard order #{id}",
        "verify.deadline": "Complete within {secs} s (by {time} UTC)",
        "verify.action": "Open zovocard.com/direct → this order → Complete verification",
        "gw.refused": "Payment gateway {label} refused a new payment: {message}",
        "gw.refused_hint": "New orders fall through to the next gateway; fix it at the gateway",
        "gw.unreachable": "Payment gateway {label} is unreachable",
        "gw.unreachable_hint": "New orders fall through to the next gateway",
        "gw.none": "No payment gateway accepted the order: buyers cannot pay",
        "gw.none_hint": "Check every gateway in Payment gateways now",
        "security.staff_signin": "Staff sign-in: {who} ({method}) from {ip}",
        "security.staff_signin_new": "Staff sign-in from a NEW address: {who} ({method}) from "
        "{ip}. Not you? End all sessions and change the password at once",
        "security.weak_signin_refused": "Somebody used a correct staff password from {ip}. It was "
        "refused, because staff need a passkey. Not you? Change the password",
        "security.passkey_refused": "A staff passkey was refused (wrong signature or counter), "
        "from {ip}",
        "security.passkey_added": "New staff passkey: {name}, added from {ip}. Not you? Remove it",
        "security.passkey_removed": "Staff passkey removed: {name}, from {ip}",
        "security.staff_auth_reset": "Operator command: the passkeys of a staff account were "
        "removed on the server",
        "security.confirmed": "Confirmed change: {action}, from {ip}",
        "security.confirmed_line": "{field}: {old} -> {new}",
        "security.confirm_refused": "A confirmation was refused: {action}, from {ip}",
        "security.token_address": "API token {name} was used from an address that is not on its "
        "list: {ip}. Revoke it if this was not you",
        "security.login_attack_ip": "{count} refused sign-ins from {ip} in {minutes} min",
        "security.login_attack_all": "{count} refused sign-ins in {minutes} min, all sources",
        "security.login_attack_blocked": "That source is now blocked for {minutes} min "
        "(automatic; remove it early under Blocked IPs)",
        "security.login_attack_hint": "The limiter is slowing them down. Check the sign-in "
        "events in the admin console, and block the source at Cloudflare if it continues",
        "ops.disk_low": "Server disk: {free} GB free of {total} GB ({pct} %)",
        "ops.disk_low_hint": "Payments and orders stop when it is full: free space now (old "
        "images, logs, backups; docs/production.md)",
        "ops.collector_stale": "The server status file is missing or more than 20 minutes old, so "
        "crashed services and missed backups would go unnoticed",
        "ops.collector_hint": "Check /etc/cron.d/kesiv-ops-status and "
        "/var/log/kesiv-ops-status.log on the production host",
        "ops.containers_unread": "The state of the services could not be read from Docker",
        "ops.backup_stale": "The last complete backup is {hours} h old ({last})",
        "ops.backup_stale_hint": "It should run every day at 19:00 UTC: check "
        "/var/log/kesiv-backup.log on the production host",
        "ops.offsite_stale": "The newest backup with a verified off-site copy is {hours} h old "
        "({last})",
        "ops.offsite_stale_hint": "The dev box copies it every day at 20:45 UTC: check that "
        "the dev box is up and read /root/kesiv-backups/pull.log there",
        "ops.restarts": "{service}: {restarts} crash restart(s) and {oom} out-of-memory kill(s) in "
        "the last hour",
        "ops.restarts_hint": "Check its log and its memory limit",
        "ops.service_stopped": "{service} has not been running for {minutes} min",
        "ops.service_unhealthy": "{service} has been failing its health check for {minutes} min",
        "ops.service_hint": "Check with scripts/prod.sh status",
        "checkout.stuck": "{n} refused account checks in 10 minutes: {reason}",
        "checkout.broken": "A buyer was refused for a reason inside the shop, not because of their "
        "account. This affects every buyer of a direct product until it is fixed",
        "checkout.stuck_buyer": "Buyer: {who}",
        "checkout.stuck_hint": "No order exists and nothing was paid. Offer help in the chat",
        "large.line": "Large payment {amount} via {label} (previous 30-day max {prev})",
        "large.deposit": "Deposit due now {required}; paid {deposit}; short {short}: "
        "pay within 48 h or new orders are refused",
        "large.deposit_ok": "Deposit due now {required}; paid {deposit}",
        "reminder.title": "Service expiry reminder",
        "reminder.id": "Notification",
        "reminder.service": "Service",
        "reminder.buyer": "Buyer reference",
        "reminder.due": "Due",
        "reminder.unknown": "unknown",
    },
    "zh-CN": {
        "label.order_paid": "订单已付款",
        "label.chat_message": "买家新消息",
        "label.after_sales": "售后申请",
        "label.payment_review": "付款需人工核对",
        "label.reseller_application": "分销商申请",
        "label.low_stock": "卡密库存不足",
        "label.urgent_manual_paid": "紧急：人工发货订单已付款",
        "label.urgent_reminder": "紧急：买家催单",
        "label.direct_verify": "需要 Stripe 验证",
        "label.gateway_down": "支付网关异常",
        "label.large_payment": "大额付款",
        "label.supplier": "供应商需要处理",
        "label.supplier_switch": "已切换到备用供应商",
        "label.supplier_balance": "请给供应商充值",
        "label.card_range": "卡段被拒",
        "label.supplier_recovered": "供应商已恢复",
        "label.urgent_direct_verify": "紧急：需要完成 Stripe 验证",
        "label.urgent_no_gateway": "紧急：没有可用的支付网关",
        "label.urgent_disk_low": "紧急：服务器磁盘即将写满",
        "label.urgent_login_attack": "紧急：登录遭到攻击",
        "label.urgent_backup": "紧急：备份已过期",
        "label.urgent_offsite": "紧急：异地备份已过期",
        "label.urgent_restarts": "紧急：服务反复崩溃",
        "label.urgent_service_down": "紧急：服务已停止",
        "label.ops_blind": "服务器监控没有上报",
        "label.checkout_stuck": "买家卡在账号检测",
        "label.checkout_broken": "有商品无法下单",
        "label.security": "安全",
        "label.test": "测试",
        "test.body": "这是一条来自店铺设置的测试消息。",
        "order.no": "订单 {no}",
        "order.manual_ship_now": "人工发货：请立即发货",
        "order.manual": "人工发货",
        "order.auto": "自动发货",
        "order.staff": "员工代下单：{by}，店外收款 {amount}",
        "order.second_payment": "重复付款，请退款：交易号 {trade}",
        "order.expedite": "买家请求立即发货（人工发货订单）",
        "stock.after_order": "本单之后可用库存：{n}",
        "aftersales.reason": "原因：{reason}",
        "chat.from": "来自 {who}",
        "chat.type": "类型：{type}",
        "reseller.store": "店铺：{slug}",
        "reseller.applicant": "申请人：{who}",
        "job.dead": "发货任务 {topic} #{id} 失败 {n} 次，已被丢弃",
        "job.maybe_undelivered": "订单 {order} 可能未发货",
        "pay.stale": "订单 {no} 的付款已超过 24 小时未确认",
        "pay.check_gateway": "请在支付网关后台核对",
        "proc.job_stuck": "采购任务 {job} 状态为 {state}（{code}）",
        "proc.order_waits": "订单 {order} 正在等待供应商发码",
        "proc.void_failed": "任务 {job}：订单 {order} 的供应商码/卡未能作废，可能仍然有效。"
        "请在供应商处删除或重试作废",
        "proc.direct_done": "任务 {job}：订单 {order} 在供应商已为买家账号完成订阅后被退款或关闭，"
        "无法通过接口撤销，请决定如何与供应商追偿",
        "proc.sessions_overdue": "{n} 份买家会话密文超过最长保存时间：采购进程未在清理。"
        "直充下单已暂停，请检查采购进程",
        "proc.offer_off": "直充货源 ...{offer} 因连续拒付被关闭，请检查付款卡后重新启用",
        "proc.cost_over": "直充任务 ...{offer}：已完成订单成本超出预算，请核对供应商价格与成本估算",
        "proc.switched": "{frm} 未能发货，订单已转给 {to}，未扣款",
        "proc.switch_why": "原因：{reason}（{code}）",
        "proc.last_supplier": "最后尝试的供应商：{supplier}",
        "proc.switch_todo": "建议：{todo}",
        "proc.sms_backup": "{frm} 没有提供国家 {country} 的号码，已改由 {to} 提供",
        "proc.issuer_backup": "{frm} 未能为 ZZSHU 订单开卡，已改由 {to} 开卡",
        "proc.range_refused": "{product} 拒绝了卡段 {bin} 的卡（尾号 {last4}），未扣款（{code}）",
        "proc.range_next": "订单将在 {supplier} 用其他卡段的卡再试一次。"
        "如果成功，被拒的卡段暂停一天",
        "proc.cooldown": "{supplier} 连续 {n} 笔 {product} 订单失败（均未扣款）。"
        "{hours} 小时内新订单优先走其他供应商，之后会自动重试",
        "proc.recovered": "{supplier} 已成功完成一笔 {product} 订单，恢复正常优先级",
        "why.balance": "余额不足",
        "why.price": "价格超出您设置的上限",
        "why.amount": "下单过程中价格或开卡金额发生变化",
        "why.checkout": "付款页面被拦截，未到发卡行",
        "why.sign_in": "不接受买家的登录信息",
        "why.silent": "没有响应",
        "why.stock": "目前不提供该商品",
        "why.card": "没有可用于付款的卡",
        "why.two_cards": "两张不同卡段的卡都被拒绝，原因很可能不在卡",
        "why.range": "卡被拒绝，且没有其他卡段可用",
        "why.paused": "因之前多次失败已暂停",
        "why.other": "拒绝了该订单",
        "todo.balance": "请给 {supplier} 充值",
        "todo.price": "请核对其价格；上限在「供应商 → 卡片资金」中设置",
        "todo.checkout": "暂时无需处理，店铺不会再用这张卡购买该商品",
        "todo.silent": "请查看其网站；如果已停机，备用供应商会继续发货",
        "todo.card": "请在「供应商 → 卡片资金」中检查卡片和每日额度",
        "todo.two_cards": "暂时无需处理；如果下一个供应商也失败，"
        "请让买家检查账号（国家、未付款的套餐）或换一个账号",
        "todo.range": "请在「供应商 → 卡片资金」中查看卡段，并添加新的卡段",
        "todo.other": "如果再次收到此消息，请转给开发人员",
        "proc.wallet_short": "余额不够购买：{plans}",
        "proc.zzshu_card": "zzshu 任务 ...{offer}：专用卡余额未退回钱包（卡号见任务时间线），"
        "请人工处理",
        "proc.supplier_paused": "供应商 {code}（{env}）已暂停接收新订单",
        "proc.pause_reason": "原因：{reason}（{kind}）",
        "proc.wallet_low": "{code} 钱包余额偏低：{balance} USD（低于 {limit} USD 提醒）",
        "proc.points_low": (
            "card.zzshu.pro 积分偏低：剩余 {points}（{limit} 及以下提醒）；每成功一单消耗 1 点"
        ),
        "proc.points_low_hint": "请到 card.zzshu.pro 购买积分，以免新的 zzshu 订单无法处理",
        "proc.cap_80": "每日开卡充值额度已用 80%：今日已用 {spent} / {cap} USD",
        "proc.cap_reached": (
            "每日开卡充值额度已用完（{cap} USD）：新的卡充值将等到 UTC 00:00 或调高额度后进行"
        ),
        "proc.cap_hint": "如有需要，请在采购资金设置中调高每日额度",
        "proc.wallet_low_hint": "请给供应商钱包充值，以免无法开新卡和自动充值",
        "proc.sms_wallet_hint": "请给该短信供应商充值，以免买家拿不到号码",
        "verify.vendor_order": "ZovoCard 订单 #{id}",
        "verify.deadline": "请在 {secs} 秒内完成（截止 {time} UTC）",
        "verify.action": "打开 zovocard.com/direct → 此订单 → 完成验证",
        "gw.refused": "支付网关 {label} 拒绝了新的付款：{message}",
        "gw.refused_hint": "新订单会自动切换到下一个网关；请到网关方处理",
        "gw.unreachable": "支付网关 {label} 无法连接",
        "gw.unreachable_hint": "新订单会自动切换到下一个网关",
        "gw.none": "没有任何支付网关接受该订单：买家无法付款",
        "gw.none_hint": "请立即检查所有支付网关",
        "security.staff_signin": "员工登录：{who}（{method}），来自 {ip}",
        "security.staff_signin_new": "员工从新地址登录：{who}（{method}），来自 {ip}。"
        "如非本人操作，请立即结束所有会话并修改密码",
        "security.weak_signin_refused": "有人从 {ip} 使用了正确的员工密码，已被拒绝"
        "（员工必须使用通行密钥）。如非本人操作，请修改密码",
        "security.passkey_refused": "员工通行密钥被拒绝（签名或计数器不正确），来自 {ip}",
        "security.passkey_added": "新增员工通行密钥：{name}，来自 {ip}。如非本人操作，请删除",
        "security.passkey_removed": "员工通行密钥已删除：{name}，来自 {ip}",
        "security.staff_auth_reset": "运维命令：服务器上删除了某员工账号的通行密钥",
        "security.confirmed": "已确认的更改：{action}，来自 {ip}",
        "security.confirmed_line": "{field}：{old} -> {new}",
        "security.confirm_refused": "一次确认被拒绝：{action}，来自 {ip}",
        "security.token_address": "API 令牌 {name} 从名单外的地址使用：{ip}。如非本人操作，请撤销",
        "security.login_attack_ip": "{minutes} 分钟内来自 {ip} 的登录被拒 {count} 次",
        "security.login_attack_all": "{minutes} 分钟内登录被拒 {count} 次（所有来源）",
        "security.login_attack_blocked": "该来源已被封禁 {minutes} 分钟"
        "（自动；可在「IP 封禁」中提前解除）",
        "security.login_attack_hint": "限流正在拦截。请在后台查看登录事件；"
        "如果持续，请在 Cloudflare 封禁来源",
        "ops.disk_low": "服务器磁盘：剩余 {free} GB / 共 {total} GB（{pct}%）",
        "ops.disk_low_hint": "磁盘写满后支付和订单都会中断："
        "请立即清理空间（旧镜像、日志、备份；见 docs/production.md）",
        "ops.collector_stale": "服务器状态文件缺失或已超过 20 分钟未更新，"
        "服务崩溃和备份失败将无法被发现",
        "ops.collector_hint": "请在生产服务器检查 /etc/cron.d/kesiv-ops-status 和 "
        "/var/log/kesiv-ops-status.log",
        "ops.containers_unread": "无法从 Docker 读取各服务的状态",
        "ops.backup_stale": "最近一次完整备份已是 {hours} 小时前（{last}）",
        "ops.backup_stale_hint": "备份应在每天 19:00 UTC（北京时间 03:00）运行，"
        "请查看生产服务器的 /var/log/kesiv-backup.log",
        "ops.offsite_stale": "最近一份已核验的异地备份是 {hours} 小时前的（{last}）",
        "ops.offsite_stale_hint": "开发机每天 20:45 UTC（北京时间 04:45）拉取备份，"
        "请确认开发机在线并查看其 /root/kesiv-backups/pull.log",
        "ops.restarts": "{service}：最近 1 小时崩溃重启 {restarts} 次，内存不足被终止 {oom} 次",
        "ops.restarts_hint": "请检查该服务的日志和内存上限",
        "ops.service_stopped": "{service} 已停止运行 {minutes} 分钟",
        "ops.service_unhealthy": "{service} 健康检查已连续失败 {minutes} 分钟",
        "ops.service_hint": "请用 scripts/prod.sh status 检查",
        "checkout.stuck": "10 分钟内账号检测被拒 {n} 次：{reason}",
        "checkout.broken": "买家下单被拒，原因在店铺内部，与买家账号无关。"
        "修复前，直充商品的所有买家都会受影响",
        "checkout.stuck_buyer": "买家：{who}",
        "checkout.stuck_hint": "尚未生成订单，买家也没有付款。可在聊天中主动联系协助",
        "large.line": "大额付款 {amount}，网关 {label}（此前 30 天最大 {prev}）",
        "large.deposit": "当前应缴保证金 {required}；已缴 {deposit}；差额 {short}："
        "请在 48 小时内补缴，否则新订单将被拒绝",
        "large.deposit_ok": "当前应缴保证金 {required}；已缴 {deposit}",
        "reminder.title": "服务到期提醒",
        "reminder.id": "通知编号",
        "reminder.service": "服务",
        "reminder.buyer": "买家编号",
        "reminder.due": "到期时间",
        "reminder.unknown": "未知",
    },
}


@dataclass(frozen=True)
class T:
    """A catalog sentence with its values; rendered in the tenant's language when sent. A value may
    be a catalog sentence itself."""

    key: str
    params: dict[str, Any] = field(default_factory=dict)

    def __init__(self, key: str, **params: Any) -> None:
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "params", params)


Line = str | T


def tr(lang: str, key: str, **params: Any) -> str:
    """Catalog text in ``lang`` (English when the language or the key is missing)."""
    table = TEXTS.get(lang, TEXTS[DEFAULT_LANG])
    template = table.get(key) or TEXTS[DEFAULT_LANG].get(key, key)
    try:
        return template.format(**params)
    except (KeyError, IndexError):
        return template


def render(lang: str, line: Line) -> str:
    if not isinstance(line, T):
        return line
    return tr(lang, line.key, **{k: render(lang, v) for k, v in line.params.items()})


def language(cfg: dict[str, Any]) -> str:
    lang = cfg.get("telegram_language", DEFAULT_LANG)
    return lang if lang in TEXTS else DEFAULT_LANG


_tasks: set[asyncio.Task[Any]] = set()


def spawn(coro: Coroutine[Any, Any, Any]) -> None:
    """Run ``coro`` in the background; the task is held so it is not garbage collected."""
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:  # no loop (should not happen in the API): drop quietly
        coro.close()
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def drain() -> None:
    """Wait for in-flight notifications (tests, shutdown)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


def mask_email(email: str) -> str:
    """``alice@example.com`` -> ``a***@example.com`` (never the full address)."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def admin_link(res: Resources, path: str) -> str:
    return f"{res.settings.public_base_url.rstrip('/')}/admin/{path.lstrip('/')}"


def build_text(
    event: str,
    lines: Sequence[Line],
    link: str | None = None,
    label: Line | None = None,
    lang: str = DEFAULT_LANG,
) -> str:
    """HTML message: bold label, escaped body lines, optional link. Catalog entries are rendered
    in ``lang`` first and escaped afterwards, values included."""
    head = render(lang, label) if label is not None else tr(lang, f"label.{event}")
    parts = [
        f"<b>{html.escape(head)}</b>",
        *(html.escape(render(lang, x)) for x in lines),
    ]
    if link:
        parts.append(html.escape(link))
    return "\n".join(parts)


async def _post(res: Resources, token: str, chat_id: str, text: str) -> bool:
    try:
        r = await res.http.post(
            API.format(token=token),
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=TIMEOUT_S,
        )
        if r.status_code != 200:
            log.warning("telegram send failed: http %s", r.status_code)
            return False
        return True
    except Exception as exc:  # network, timeout, TLS ...  never log str(exc) (may hold the URL)
        log.warning("telegram send failed: %s", type(exc).__name__)
        return False


async def notify(
    res: Resources,
    tenant_id: uuid.UUID,
    event: str,
    text: str | Callable[[str], str],
    *,
    once: tuple[str, int] | None = None,
) -> bool:
    """Send ``text`` to every configured chat when enabled for ``event``. Never raises.
    A callable ``text`` receives the tenant's notification language and returns the message.

    ``once=(key, ttl_s)``: Redis SET NX EX dedupe/throttle (only claimed when a send follows).
    """
    try:
        async with tenant_session(res.maker, tenant_id) as db:
            cfg = section(await tenant_settings(db, tenant_id), "notifications")
            if not cfg["telegram_enabled"] or not cfg.get(f"event_{event}", False):
                return False
            chats = cfg["telegram_chat_ids"]
            lang = language(cfg)
            token = await secretbox.get_secret(db, res.settings, tenant_id, "telegram_bot_token")
        if not token or not chats:
            return False
        if callable(text):
            text = text(lang)
        if once is not None:
            key, ttl = once
            if not await res.redis.set(f"tg:{tenant_id}:{key}", "1", nx=True, ex=ttl):
                return False
        results = [await _post(res, token, c, text) for c in chats]
        return any(results)
    except Exception as exc:
        log.warning("telegram notify failed: %s", type(exc).__name__)
        return False


def notify_bg(
    res: Resources,
    tenant_id: uuid.UUID,
    event: str,
    lines: Sequence[Line],
    *,
    link: str | None = None,
    once: tuple[str, int] | None = None,
    label: Line | None = None,
) -> None:
    body = list(lines)
    spawn(
        notify(
            res,
            tenant_id,
            event,
            lambda lang: build_text(event, body, link, label, lang),
            once=once,
        )
    )


async def send_test(res: Resources, tenant_id: uuid.UUID) -> tuple[bool, str | None]:
    """Admin test: ignores the enable/event toggles, reports a short error code. Never raises."""
    try:
        async with tenant_session(res.maker, tenant_id) as db:
            cfg = section(await tenant_settings(db, tenant_id), "notifications")
            token = await secretbox.get_secret(db, res.settings, tenant_id, "telegram_bot_token")
    except Exception as exc:  # e.g. unseal failure after key rotation
        log.warning("telegram test: config unavailable (%s)", type(exc).__name__)
        return False, "config_error"
    if not token:
        return False, "no_token"
    if not cfg["telegram_chat_ids"]:
        return False, "no_chat"
    text = build_text("test", [T("test.body")], lang=language(cfg))
    ok = [await _post(res, token, c, text) for c in cfg["telegram_chat_ids"]]
    return (True, None) if all(ok) else (False, "send_failed")


# ------------------------------------------------------------------ event helpers
def order_lines(order: Any) -> list[Line]:
    return [
        T("order.no", no=order.order_no),
        f"{order.title}",
        f"{fmt(order.amount_minor)} {order.currency}",
    ]


def order_event(
    res: Resources,
    order: Any,
    event: str,
    extra: Sequence[Line] | None = None,
    once_suffix: str = "",
    label: Line | None = None,
) -> None:
    """Notify about one order (plain attributes only: safe to call after commit)."""
    notify_bg(
        res,
        order.tenant_id,
        event,
        [*order_lines(order), *(extra or [])],
        link=admin_link(res, "orders"),
        once=(f"{event}:{order.id}{once_suffix}", 7 * 86400),
        label=label,
    )


def outcome_events(
    res: Resources, orders: list[Any], dup_trade_no: str | Sequence[str] | None = None
) -> None:
    """After a settled payment: paid -> order_paid (+ low stock); manual_review -> review.
    Never raises: runs inline on the payment-notify path after commit.

    ``dup_trade_no`` may be several trades (a merged reconciliation outcome): each is a separate
    refund owed, so each gets its own alert rather than being folded into one."""
    try:
        _outcome_events(res, orders)
        dups = [dup_trade_no] if isinstance(dup_trade_no, str) else list(dup_trade_no or ())
        for dup in dict.fromkeys(d for d in dups if d):
            # a second paid trade: never throttled behind the first review alert
            for o in orders:
                order_event(
                    res,
                    o,
                    "payment_review",
                    [T("order.second_payment", trade=dup[:32])],
                    once_suffix=f":{dup[:64]}",
                )
    except Exception as exc:  # a notification bug must not fail a notify reply
        log.warning("telegram outcome events skipped (%s)", type(exc).__name__)


def _outcome_events(res: Resources, orders: list[Any]) -> None:
    for o in orders:
        if o.status == "paid":
            if o.delivery_mode == "manual" and o.kind == "goods":
                # one notice, marked urgent: staff must ship by hand (no second alert)
                order_event(
                    res,
                    o,
                    "order_paid",
                    [T("order.manual_ship_now")],
                    label=T("label.urgent_manual_paid"),
                )
            else:
                mode = T("order.manual" if o.delivery_mode == "manual" else "order.auto")
                order_event(res, o, "order_paid", [mode] if o.kind == "goods" else [o.kind])
            if o.delivery_mode == "auto_card" and o.product_id is not None:  # pool only
                spawn(low_stock_check(res, o.tenant_id, o.product_id, o.qty, o.title))
        elif o.status == "manual_review":
            order_event(res, o, "payment_review")


async def low_stock_check(
    res: Resources, tenant_id: uuid.UUID, product_id: uuid.UUID, qty: int, title: str
) -> None:
    """Throttled per product (1 h) once available cards, minus this order's, drop below 3."""
    try:
        from sqlalchemy import func, select

        from app.models import CardStock

        async with tenant_session(res.maker, tenant_id) as db:
            avail = await db.scalar(
                select(func.count())
                .select_from(CardStock)
                .where(
                    CardStock.tenant_id == tenant_id,
                    CardStock.product_id == product_id,
                    CardStock.status == "available",
                )
            )
        left = int(avail or 0) - qty
        if left >= LOW_STOCK_BELOW:
            return
        await notify(
            res,
            tenant_id,
            "low_stock",
            lambda lang: build_text(
                "low_stock",
                [title, T("stock.after_order", n=max(left, 0))],
                admin_link(res, "inventory"),
                lang=lang,
            ),
            once=(f"low_stock:{product_id}", 3600),
        )
    except Exception as exc:
        log.warning("low stock check failed: %s", type(exc).__name__)
