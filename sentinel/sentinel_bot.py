#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
哨兵 bot —— 跑在 Altare 免费容器上的「VM/bot 掉线外部探针」
被动探测 + KOOK 告警，独立通道：即使宿主机关了、VM 也关了，哨兵照样能报。

设计：
  双探测：① 公网面板域名 HTTP 健康 ② KOOK bot 自身在线状态（get-online-status）
  防抖：连续 FAIL_THRESHOLD 次异常才告警；连续 OK 次成功才解除，避免抖动误报
  静默期：启动后 STARTUP_GRACE 秒内不告警（等自己网络就绪）
  心跳：每 HEARTBEAT_HOURS 小时发一条「我还活着」，确认哨兵本身没挂
  纯标准库、单文件、无 systemd（用 nohup/tmux 常驻）

配置：同目录 sentinel_config.json
"""

import json
import os
import sys
import time
import logging
import urllib.request
import urllib.error

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "sentinel_config.json")
STATE_PATH = os.path.join(BASE, "sentinel_state.json")

KOOK_API = "https://www.kookapp.cn/api/v3"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(os.path.join(BASE, "sentinel.log"), encoding="utf-8"),
    ],
)
log = logging.getLogger("sentinel")


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    try:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
    except Exception as e:
        log.warning("state 写入失败: %s", e)


def send_kook(cfg, text, max_retries=3):
    """KOOK 发消息。域名必须 .cn，鉴权必须 'Bot <token>'（历史坑）。"""
    token = cfg.get("kook_token", "")
    channel = cfg.get("alert_channel", "")
    if not token or not channel:
        log.error("缺少 kook_token / alert_channel")
        return False
    last_err = None
    for attempt in range(1, max_retries + 1):
        payload = json.dumps(
            {"type": 1, "target_id": channel, "content": text}, ensure_ascii=False
        ).encode("utf-8")
        req = urllib.request.Request(
            KOOK_API + "/message/create",
            data=payload,
            headers={"Authorization": "Bot " + token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("code") == 0:
                    return True
                last_err = "code=%s msg=%s" % (data.get("code"), data.get("message"))
                log.error("KOOK API 错误: %s", last_err)
        except Exception as e:
            last_err = str(e)
            log.warning("KOOK 发送失败(%d/%d): %s", attempt, max_retries, e)
        if attempt < max_retries:
            time.sleep(3)
    log.error("KOOK 发送最终失败: %s", last_err)
    return False


def probe_http(url, timeout=10, expect_status=None):
    """探测面板域名。返回 (ok, 描述)。"""
    if not url:
        return True, "未配置(跳过)"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "sentinel-bot/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.getcode()
            if expect_status:
                ok = code == expect_status
            else:
                ok = 200 <= code < 400
            return ok, "HTTP %s" % code
    except urllib.error.HTTPError as e:
        return False, "HTTP %s" % e.code
    except Exception as e:
        return False, str(e)[:120]


def probe_kook_online(token, timeout=10):
    """查 KOOK bot 自身在线状态。返回 (ok, 描述)。"""
    if not token:
        return True, "未配置(跳过)"
    try:
        req = urllib.request.Request(
            KOOK_API + "/user/get-online-status",
            headers={"Authorization": "Bot " + token},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("code") != 0:
                return False, "API code=%s" % data.get("code")
            online = bool((data.get("data") or {}).get("online"))
            return online, "online=%s" % online
    except Exception as e:
        return False, str(e)[:120]


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def main():
    cfg = load_config()
    token = cfg.get("kook_token", "")
    panel_url = cfg.get("panel_url", "")
    expect_status = cfg.get("panel_expect_status")
    interval = int(cfg.get("check_interval", 60))
    threshold = int(cfg.get("fail_threshold", 3))
    ok_threshold = int(cfg.get("ok_threshold", 2))
    grace = int(cfg.get("startup_grace", 180))
    hb_hours = float(cfg.get("heartbeat_hours", 24))
    probe_kook = bool(cfg.get("probe_kook_online", True))

    started = time.time()
    state = load_state()
    fail_count = int(state.get("fail_count", 0))
    alarmed = bool(state.get("alarmed", False))
    last_hb = float(state.get("last_heartbeat", 0))

    log.info(
        "哨兵启动 | 面板=%s | KOOK探测=%s | 间隔=%ss | 失败阈值=%d | 宽限=%ss",
        panel_url or "未配置", probe_kook, interval, threshold, grace,
    )
    send_kook(cfg, "🛰️ 哨兵已启动，开始监控 bot 在线状态。")

    while True:
        problems = []
        details = []
        ok1, d1 = probe_http(panel_url, expect_status=expect_status)
        details.append("面板:%s(%s)" % ("OK" if ok1 else "FAIL", d1))
        if not ok1:
            problems.append("面板不可达(%s)" % d1)

        if probe_kook:
            ok2, d2 = probe_kook_online(token)
            details.append("KOOK:%s(%s)" % ("OK" if ok2 else "FAIL", d2))
            if not ok2:
                problems.append("KOOK bot 离线(%s)" % d2)

        all_ok = not problems
        in_grace = (time.time() - started) < grace
        detail_str = " | ".join(details)

        if all_ok:
            if fail_count:
                log.info("探测恢复，失败计数清零")
            fail_count = 0
            if alarmed:
                # 连续 ok_threshold 次全绿才解除告警（简化：此处已连续成功一次即清零计数）
                recover_count = int(state.get("recover_count", 0)) + 1
                state["recover_count"] = recover_count
                if recover_count >= ok_threshold:
                    send_kook(cfg, "✅ 已恢复：bot 与面板均在线。\n%s\n%s" % (detail_str, now_str()))
                    alarmed = False
                    state["recover_count"] = 0
                    log.info("告警已解除")
                save_state(state)
        else:
            fail_count += 1
            state["recover_count"] = 0
            log.warning("探测异常(%d/%d): %s", fail_count, threshold, detail_str)
            if fail_count >= threshold and not alarmed and not in_grace:
                msg = (
                    "🚨 bot 疑似离线！连续 %d 次探测异常。\n"
                    "%s\n时间：%s\n\n（宿主/VM 全关时哨兵仍可发出此告警）"
                    % (fail_count, "\n".join("· " + p for p in problems), now_str())
                )
                if send_kook(cfg, msg):
                    alarmed = True
                    log.error("已发出离线告警")
            save_state(state)

        state["fail_count"] = fail_count
        state["alarmed"] = alarmed
        save_state(state)

        # 心跳：确认哨兵本身还活着
        if hb_hours > 0 and (time.time() - last_hb) >= hb_hours * 3600:
            if send_kook(cfg, "🛰️ 哨兵心跳：正常运行中。\n%s\n%s" % (detail_str, now_str())):
                last_hb = time.time()
                state["last_heartbeat"] = last_hb
                save_state(state)

        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("哨兵退出")
    except Exception as e:
        log.exception("哨兵崩溃: %s", e)
        raise
